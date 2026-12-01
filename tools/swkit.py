#!/usr/bin/env python3
"""swkit - drive a Nintendo Switch running sys-botbase from a PC (scripts and AI agents).

Works with the switch-autodev-kit sysmodule (fast screen grid, sysinfo, SD files, remote reboot) and, with
fallbacks, with stock sys-botbase 2.5. Python 3.8+, standard library only. Every command prints ONE JSON
object on stdout; progress goes to stderr.

Console selection: --console NAME (consoles.json) or --host / $SWITCH_HOST.
Run `swkit.py -h` and `swkit.py <command> -h`. Exit codes: 0 ok, 1 error, 2 usage, 3 busy (lease/alert),
4 timeout, 5 refused (unsafe state), 6/7/8/10 reboot outcomes (see README).
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import time
import zlib
import struct
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import jpegdc  # noqa: E402

VERSION = "0.3.0"
BUTTONS = ("A B X Y L R ZL ZR PLUS MINUS LSTICK RSTICK DUP DDOWN DLEFT DRIGHT HOME CAPTURE").split()
SYSBOTBASE_TID = "430000000000000B"
EXIT_OK, EXIT_ERR, EXIT_USAGE, EXIT_BUSY, EXIT_TIMEOUT, EXIT_REFUSED = 0, 1, 2, 3, 4, 5


class SwkitError(RuntimeError):
    def __init__(self, msg, code=EXIT_ERR, **extra):
        super().__init__(msg)
        self.code = code
        self.extra = extra


def log(*a):
    print("[swkit]", *a, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- configuration

def state_dir() -> Path:
    if os.environ.get("SWITCH_KIT_STATE"):
        return Path(os.environ["SWITCH_KIT_STATE"])
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "switch-autodev-kit"
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "switch-autodev-kit"


def load_consoles() -> dict:
    cands = [os.environ.get("SWITCH_CONSOLES"), "consoles.json",
             str(Path.home() / ".config" / "switch-autodev-kit" / "consoles.json")]
    for c in cands:
        if c and Path(c).is_file():
            return json.loads(Path(c).read_text(encoding="utf-8"))
    return {}


def resolve_console(args) -> dict:
    cons = load_consoles()
    name = args.console or os.environ.get("SWITCH_CONSOLE")
    cfg = {}
    if name:
        if name not in cons:
            raise SwkitError(f"console '{name}' not in consoles.json", EXIT_USAGE)
        cfg = dict(cons[name])
        cfg["name"] = name
    host = args.host or cfg.get("host") or os.environ.get("SWITCH_HOST")
    if not host:
        raise SwkitError("no console: pass --console NAME, --host, or set SWITCH_HOST", EXIT_USAGE)
    cfg["host"] = host
    cfg["port"] = int(args.port or cfg.get("port") or os.environ.get("SWITCH_PORT") or 6000)
    cfg.setdefault("name", re.sub(r"[^A-Za-z0-9_.-]", "_", host))
    return cfg


# ---------------------------------------------------------------- connection

class Conn:
    """One TCP connection to sys-botbase. Every command is followed by an empty 'fence' line so stock builds flush."""

    def __init__(self, host, port=6000, timeout=10.0):
        self.host, self.port, self.timeout = host, port, timeout
        try:
            self.s = socket.create_connection((host, port), timeout=timeout)
        except OSError as e:
            raise SwkitError(f"cannot connect to {host}:{port}: {e}")
        self.buf = b""

    def close(self):
        try:
            self.s.close()
        except OSError:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def send(self, line: str, fence=True, payload: bytes = b""):
        data = line.encode("ascii") + b"\r\n" + payload + (b"\r\n" if fence else b"")
        self.s.settimeout(self.timeout)
        self.s.sendall(data)

    def _fill(self, deadline):
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise SwkitError("reply timeout", EXIT_TIMEOUT)
        self.s.settimeout(rem)
        try:
            d = self.s.recv(1 << 16)
        except socket.timeout:
            raise SwkitError("reply timeout", EXIT_TIMEOUT)
        if not d:
            raise SwkitError("connection closed by console")
        self.buf += d

    def line(self, timeout=None, maximum=16 << 20) -> str:
        deadline = time.monotonic() + (timeout or self.timeout)
        while b"\n" not in self.buf:
            if len(self.buf) > maximum:
                raise SwkitError("oversized reply")
            self._fill(deadline)
        ln, self.buf = self.buf.split(b"\n", 1)
        return ln.rstrip(b"\r").decode("ascii", "replace")

    def exact(self, n, timeout=None) -> bytes:
        deadline = time.monotonic() + (timeout or max(self.timeout, n / 200_000))
        while len(self.buf) < n:
            self._fill(deadline)
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def query(self, cmd, timeout=None) -> str:
        self.send(cmd)
        return self.line(timeout)

    def drain(self, wait=0.3):
        """Discard anything still arriving (used after commands stock builds don't answer)."""
        end = time.monotonic() + wait
        self.s.settimeout(0.05)
        while time.monotonic() < end:
            try:
                d = self.s.recv(1 << 16)
                if not d:
                    break
            except (socket.timeout, OSError):
                continue
        self.buf = b""


def caps(conn: Conn) -> dict:
    """Detect build features. rebootCaps is ignored by stock builds (no reply), so a short timeout is used."""
    v = conn.query("getVersion")
    out = {"version": v, "kit": False, "uptime": None, "sysinfo": False}
    conn.send("rebootCaps")
    try:
        ln = conn.line(timeout=1.5)
        if ln.startswith("rebootTo 1"):
            out["kit"] = True
            m = re.search(r"uptime=(\d+)", ln)
            out["uptime"] = int(m.group(1)) if m else None
    except SwkitError:
        conn.drain(0.1)
    if out["kit"]:
        conn.send("sysinfo")
        try:
            ln = conn.line(timeout=2.5)
            out["sysinfo"] = ln.startswith("SYSINFO")
        except SwkitError:
            conn.drain(0.1)
    return out


def title_id(conn) -> str | None:
    t = conn.query("getTitleID").strip().upper()
    return None if (not t or set(t) == {"0"}) else t


def parse_kv(line: str) -> dict:
    out = {}
    for tok in line.split()[1:]:
        if "=" in tok:
            k, v = tok.split("=", 1)
            out[k] = int(v) if re.fullmatch(r"-?\d+", v) else v
    return out


# ---------------------------------------------------------------- screen

_NO_EXT = set()   # extension commands this process found unsupported (stock sysmodule)


def grab_jpeg(conn: Conn, kit=None) -> bytes:
    if kit is not False and "pixelPeekBin" not in _NO_EXT:
        conn.send("pixelPeekBin")
        try:
            hdr = conn.line(timeout=1.5)
            if hdr.startswith("JPG "):
                return conn.exact(int(hdr.split()[1]))
            if hdr.startswith("ERR"):
                raise SwkitError(hdr)
        except SwkitError as e:
            if "ERR" in str(e):
                raise
            _NO_EXT.add("pixelPeekBin")
            conn.drain(0.2)   # stock build: no reply to pixelPeekBin
    h = conn.query("pixelPeek", timeout=20)
    if not h or h.startswith("ERR") or len(h) % 2 or not re.fullmatch(r"[0-9A-Fa-f]+", h):
        raise SwkitError("pixelPeek returned no JPEG (a library applet in front? try `swkit recover`)",
                         reply=h[:80])
    return bytes.fromhex(h)


def grab_grid(conn: Conn, kit=None):
    """(w, h, rgb) 160x90 block colours: sysmodule screenGrid, else PC decode of a pixelPeek JPEG."""
    if kit is not False and "screenGrid" not in _NO_EXT:
        conn.send("screenGrid")
        try:
            hdr = conn.line(timeout=1.5)
            if hdr.startswith("GRID "):
                _, w, h = hdr.split()
                w, h = int(w), int(h)
                return w, h, conn.exact(w * h * 3)
            _NO_EXT.add("screenGrid")   # ERR reply (e.g. the step-1 build)
        except SwkitError:
            _NO_EXT.add("screenGrid")
            conn.drain(0.2)
    w, h, rgb = jpegdc.decode(grab_jpeg(conn, kit))
    return w, h, rgb


def classify(w, h, rgb, tile_count=6) -> dict:
    """Classify a 160x90 grid. Screens: dark, hbmenu, dialog (dimmed + light box, e.g. NetLoader / close prompt),
    start ("Press A" lock screen after boot), lock3 ("press the same button three times", unverified), picker
    (profile selection, unverified), home (+ selected tile index), other (a game / app / unknown)."""
    def px(x, y):
        i = ((min(y, h * 8 - 1) // 8) * w + min(x, w * 8 - 1) // 8) * 3
        return rgb[i], rgb[i + 1], rgb[i + 2]

    def lum(x, y):
        r, g, b = px(x, y)
        return (r * 77 + g * 150 + b * 29) >> 8

    top, mid, bot = lum(640, 30), lum(640, 360), lum(640, 700)
    mean4 = (top + lum(40, 360) + lum(1240, 360) + bot) / 4
    blue = sum(1 for x in (20, 300, 600, 900) if px(x, 712)[2] - px(x, 712)[0] > 50)
    res = {"screen": "other", "tile": None}
    if max(rgb) < 20:
        res["screen"] = "dark"
        res["detail"] = "black"
        return res
    if blue >= 3:
        res["screen"] = "dialog" if 100 <= top <= 175 and mid > 200 else "hbmenu"
        return res
    if lum(20, 712) < 120 and lum(100, 650) < 120 and lum(600, 712) > 200 and lum(900, 100) > 200 and lum(1240, 360) > 200:
        res["screen"] = "start"
        return res
    if lum(640, 266) < 80 and lum(558, 346) < 80 and lum(20, 300) > 200 and lum(200, 320) > 200 and lum(640, 100) > 200:
        res["screen"] = "lock3"
        return res
    if mean4 < 80:
        res["screen"] = "dark"
        return res
    if 90 <= top < 195 and mid > 210 and bot > 210:
        res["screen"] = "picker"
        return res
    if 60 <= top <= 175 and mid > 200 and lum(40, 360) < 180:
        res["screen"] = "dialog"
        return res
    if top >= 195 and bot > 180:
        res["screen"] = "home"
        for i in range(tile_count):
            x = 235 + 270 * i
            if x >= 1280:
                break
            r, g, b = px(x, 186)
            if g - r > 30 and b - r > 30 and g > 150:
                res["tile"] = i
                break
    return res


def png_bytes(w, h, rgb, scale=1) -> bytes:
    rows = []
    for y in range(h * scale):
        src = rgb[(y // scale) * w * 3:(y // scale + 1) * w * 3]
        row = b"".join(src[x * 3:x * 3 + 3] * scale for x in range(w)) if scale > 1 else src
        rows.append(b"\x00" + row)

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w * scale, h * scale, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows), 6)) + chunk(b"IEND", b""))


def dhash(w, h, rgb) -> str:
    g = [[0] * 9 for _ in range(8)]
    for y in range(8):
        for x in range(9):
            y0, y1, x0, x1 = y * h // 8, (y + 1) * h // 8, x * w // 9, (x + 1) * w // 9
            s = k = 0
            for yy in range(y0, y1):
                for xx in range(x0, x1):
                    i = (yy * w + xx) * 3
                    s += (rgb[i] * 77 + rgb[i + 1] * 150 + rgb[i + 2] * 29) >> 8
                    k += 1
            g[y][x] = s // k if k else 0
    v = 0
    for y in range(8):
        for x in range(8):
            v = (v << 1) | (1 if g[y][x] > g[y][x + 1] else 0)
    return "%016x" % v


def hamming(a: str, b: str) -> int:
    return bin(int(a, 16) ^ int(b, 16)).count("1")


# ---------------------------------------------------------------- leases and alerts

def owner() -> str:
    if os.environ.get("SWITCH_OWNER"):
        return os.environ["SWITCH_OWNER"]
    if os.environ.get("CLAUDE_CODE_SESSION_ID"):
        return "claude-" + os.environ["CLAUDE_CODE_SESSION_ID"]
    try:
        u = getpass.getuser()
    except Exception:
        u = "user"
    return f"{u}@{socket.gethostname()}"


def lease_path(cfg) -> Path:
    return state_dir() / "locks" / f"{cfg['name']}.lock"


def read_lease(cfg):
    p = lease_path(cfg)
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        d["active"] = datetime.fromisoformat(d["expires"]) > datetime.now(timezone.utc)
        return d
    except (OSError, ValueError, KeyError):
        return None


def take_lease(cfg, tag="swkit", minutes=30, force=False):
    cur = read_lease(cfg)
    me = owner()
    if cur and cur["active"] and cur["owner"] != me and not force:
        raise SwkitError(f"console leased by {cur['owner']} (tag {cur.get('tag')}, until {cur['expires']})",
                         EXIT_BUSY, lease=cur)
    p = lease_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    d = {"owner": me, "tag": tag, "acquired": now.isoformat(), "expires": (now + timedelta(minutes=minutes)).isoformat()}
    tmp = p.with_suffix(".tmp%d" % os.getpid())
    tmp.write_text(json.dumps(d), encoding="utf-8")
    os.replace(tmp, p)
    return d


def release_lease(cfg, force=False):
    cur = read_lease(cfg)
    if not cur:
        return False
    if cur["owner"] != owner() and cur["active"] and not force:
        raise SwkitError(f"lease owned by {cur['owner']}", EXIT_BUSY)
    lease_path(cfg).unlink(missing_ok=True)
    return True


def check_lease(cfg, args):
    """Input commands refuse when another owner holds an active lease."""
    cur = read_lease(cfg)
    if cur and cur["active"] and cur["owner"] != owner() and not getattr(args, "ignore_lease", False):
        raise SwkitError(f"console leased by {cur['owner']} (tag {cur.get('tag')}); not sending input", EXIT_BUSY, lease=cur)


def alert_path(cfg) -> Path:
    return state_dir() / f"ALERT_{cfg['name']}.txt"


def write_alert(cfg, reason, frames=""):
    p = alert_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(f"ALERT {cfg['name']} {datetime.now().isoformat(timespec='seconds')}\nreason: {reason}\nframes: {frames}\n"
                 "The console may be asleep or on an unknown screen. Do not use it until a human clears this file "
                 "(swkit alert --clear).\n", encoding="utf-8")
    return str(p)


def check_alert(cfg, args):
    if alert_path(cfg).exists() and not getattr(args, "ignore_alert", False):
        raise SwkitError(f"ALERT file present ({alert_path(cfg)}): a previous recovery failed; a human must check the console",
                         EXIT_BUSY)


# ---------------------------------------------------------------- input

def press(conn, button, hold_ms=0, times=1, gap_ms=150):
    b = button.upper()
    if b not in BUTTONS:
        raise SwkitError(f"unknown button {button}", EXIT_USAGE)
    for i in range(times):
        if hold_ms:
            conn.send(f"press {b}")
            try:
                time.sleep(hold_ms / 1000)
            finally:
                conn.send(f"release {b}")
        else:
            conn.send(f"click {b}")
        if i + 1 < times:
            time.sleep(gap_ms / 1000)
    conn.query("getVersion")   # barrier: the console processed the commands


def hold_click(conn, held, clicked, ms=2000):
    held, clicked = held.upper(), clicked.upper()
    conn.send(f"press {held}")
    try:
        conn.send(f"click {clicked}")
        time.sleep(ms / 1000)
    finally:
        conn.send(f"release {held}")
    conn.query("getVersion")


# ---------------------------------------------------------------- reboot

def reboot_cmd(cfg, entry, lst, dry=False, nounlock=False, kipmatch="", hw="", payload=False, back_wait=240.0):
    """rebootTo; returns (code, lines). 0 confirmed, 10 kip guard, 5 aborted, 6 not back, 7 never went down, 8 no uptime reset."""
    host, port = cfg["host"], cfg["port"]
    cmd = (f"rebootTo {entry} {lst}" + (" dry" if dry else "") + (" nounlock" if nounlock else "")
           + (" payload" if payload else "") + (f" kipmatch={kipmatch}" if kipmatch else "") + (f" hw={hw}" if hw else ""))
    s = socket.create_connection((host, port), timeout=5)
    out = []
    try:
        s.settimeout(2.0)
        s.sendall(b"getVersion\r\n\r\n")
        try:
            s.recv(256)
        except socket.timeout:
            pass
        s.sendall(cmd.encode("ascii") + b"\r\n\r\n")
        t_cmd = time.time()
        s.settimeout(0.5)
        buf = b""
        done = False
        while time.time() - t_cmd < 25 and not done:
            try:
                c = s.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if not c:
                break
            buf += c
            while b"\n" in buf:
                ln, buf = buf.split(b"\n", 1)
                ln = ln.rstrip(b"\r").decode("ascii", "replace")
                if not ln.strip() or re.fullmatch(r"\d+\.\d+", ln.strip()):
                    continue
                out.append(ln)
                if (("GUARD:" in ln and "GUARD ok" not in ln) or "no reboot" in ln or "aborting" in ln or "dry:" in ln
                        or "rebooting" in ln):
                    done = True
        txt = "\n".join(out)
        if any("GUARD:" in l and "GUARD ok" not in l for l in out):
            return 10, out
        if "aborting" in txt or "no reboot" in txt or "failed rc=" in txt or "unreadable" in txt or "usage:" in txt:
            return 5, out
        if dry and "dry:" in txt:
            return 0, out
        # connection loss on the command's own socket = the console went down
        t0, silent, lost = time.time(), 0, False
        while time.time() - t0 < 120:
            try:
                s.settimeout(3.0)
                s.sendall(b"getVersion\r\n\r\n")
                if not s.recv(256):
                    lost = True
                    break
                silent = 0
            except socket.timeout:
                silent += 1
                if silent >= 2:
                    lost = True
                    break
            except OSError:
                lost = True
                break
            time.sleep(1.5)
        if not lost:
            return 7, out
    finally:
        s.close()
    tb = time.time()
    while time.time() - tb < back_wait:
        try:
            with Conn(host, port, timeout=3) as c:
                cp = caps(c)
            el = time.time() - t_cmd
            if cp["uptime"] is None or cp["uptime"] < el + 10:
                out.append(f"[swkit] back after {int(el)} s, uptime {cp['uptime']} s: reboot confirmed")
                return 0, out
            out.append(f"[swkit] connection lost but uptime {cp['uptime']} s did not reset")
            return 8, out
        except SwkitError:
            time.sleep(3)
    return 6, out


def to_home(cfg, tile=0, any_home=False, unlock_armed=True, timeout=240, frames_dir=None, script_presses=True):
    """After a reboot: get to HOME. A only on 'start' frames, A x3 once on 'lock3', R+A on 'picker', HOME to wake 'dark'."""
    t0 = time.monotonic()
    st = {"screen": "none", "tile": None}
    start_seen = None
    n_a = n_home = n_picker = 0
    lock_done = False
    last_a = last_home = 0.0
    i = 0
    hist = []
    while time.monotonic() - t0 < timeout:
        el = time.monotonic() - t0
        try:
            with Conn(cfg["host"], cfg["port"], timeout=8) as c:
                if frames_dir:
                    jpg = grab_jpeg(c)
                    Path(frames_dir).mkdir(parents=True, exist_ok=True)
                    w, h, rgb = jpegdc.decode(jpg)
                    st = classify(w, h, rgb)
                    (Path(frames_dir) / f"frame-{i:03d}-{st['screen']}.jpg").write_bytes(jpg)
                else:
                    st = classify(*grab_grid(c))
                hist.append([round(el, 1), st["screen"], st["tile"]])
                i += 1
                scr = st["screen"]
                if scr == "home" and (any_home or st["tile"] == tile):
                    return True, st, hist
                if scr == "home":
                    return False, dict(st, reason=f"HOME but tile {st['tile']} selected, wanted {tile} (no blind D-pad)"), hist
                if not script_presses:
                    pass
                elif scr == "start":
                    start_seen = start_seen or time.monotonic()
                    wait = 8 if (unlock_armed and el < 45) else 0
                    if time.monotonic() - start_seen >= wait and n_a < 8 and time.monotonic() - last_a >= 3:
                        press(c, "A")
                        n_a += 1
                        last_a = time.monotonic()
                        log(f"start screen: A ({n_a})")
                        time.sleep(0.7)
                        continue
                elif scr == "lock3" and not lock_done:
                    press(c, "A", times=3, gap_ms=250)
                    lock_done = True
                    log("lock screen: A x3")
                    time.sleep(3)
                    continue
                elif scr == "picker" and n_picker < 3:
                    hold_click(c, "R", "A", 2000)
                    n_picker += 1
                    log("profile picker: R+A")
                    time.sleep(3)
                    continue
                elif scr in ("dark", "other") and el >= 25 and n_home < 5 and time.monotonic() - last_home >= 20:
                    press(c, "HOME")
                    n_home += 1
                    last_home = time.monotonic()
                    log(f"no usable frame ({scr}): HOME ({n_home})")
                    time.sleep(4)
                    continue
                if scr != "start":
                    start_seen = None
        except SwkitError as e:
            hist.append([round(el, 1), "error", str(e)[:60]])
        time.sleep(2)
    return False, dict(st, reason="timeout"), hist


# ---------------------------------------------------------------- commands

def cmd_info(cfg, args):
    with Conn(cfg["host"], cfg["port"]) as c:
        cp = caps(c)
        out = {"ok": True, "version": cp["version"], "kit": cp["kit"], "uptime": cp["uptime"], "title_id": title_id(c)}
        if cp["sysinfo"]:
            out["sysinfo"] = parse_kv(c.query("sysinfo"))
    lease = read_lease(cfg)
    out["lease"] = lease if lease and lease["active"] else None
    out["alert"] = alert_path(cfg).exists()
    return out


def cmd_sysinfo(cfg, args):
    with Conn(cfg["host"], cfg["port"]) as c:
        ln = c.query("sysinfo", timeout=4)
    if not ln.startswith("SYSINFO"):
        raise SwkitError("sysinfo not supported by this sysmodule", reply=ln)
    return {"ok": True, **parse_kv(ln)}


def cmd_shot(cfg, args):
    with Conn(cfg["host"], cfg["port"], timeout=20) as c:
        t = time.perf_counter()
        jpg = grab_jpeg(c)
        ms = (time.perf_counter() - t) * 1000
    p = Path(args.output)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(jpg)
    return {"ok": True, "file": str(p.resolve()), "bytes": len(jpg), "ms": round(ms, 1), "sha256": hashlib.sha256(jpg).hexdigest()}


def cmd_grid(cfg, args):
    with Conn(cfg["host"], cfg["port"], timeout=20) as c:
        t = time.perf_counter()
        w, h, rgb = grab_grid(c)
        ms = (time.perf_counter() - t) * 1000
    out = {"ok": True, "w": w, "h": h, "ms": round(ms, 1)}
    if args.output:
        p = Path(args.output)
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.suffix.lower() == ".png":
            p.write_bytes(png_bytes(w, h, rgb, args.scale))
        else:
            p.write_bytes(rgb)
        out["file"] = str(p.resolve())
    return out


def cmd_pixel(cfg, args):
    pts = args.coords
    if len(pts) % 2 or not pts:
        raise SwkitError("pixel needs x y pairs", EXIT_USAGE)
    with Conn(cfg["host"], cfg["port"], timeout=20) as c:
        w, h, rgb = grab_grid(c)
    res = []
    for x, y in zip(pts[::2], pts[1::2]):
        if not (0 <= x < w * 8 and 0 <= y < h * 8):
            res.append(None)
            continue
        i = ((y // 8) * w + x // 8) * 3
        res.append("%02X%02X%02X" % (rgb[i], rgb[i + 1], rgb[i + 2]))
    return {"ok": True, "points": [[x, y, v] for x, y, v in zip(pts[::2], pts[1::2], res)]}


def cmd_screen(cfg, args):
    with Conn(cfg["host"], cfg["port"], timeout=20) as c:
        t = time.perf_counter()
        w, h, rgb = grab_grid(c)
        tid = title_id(c)
        ms = (time.perf_counter() - t) * 1000
    st = classify(w, h, rgb)
    out = {"ok": True, **st, "title_id": tid, "hash": dhash(w, h, rgb), "ms": round(ms, 1)}
    if args.output:
        Path(args.output).write_bytes(png_bytes(w, h, rgb, 4))
        out["file"] = str(Path(args.output).resolve())
    return out


def cmd_hash(cfg, args):
    with Conn(cfg["host"], cfg["port"], timeout=20) as c:
        w, h, rgb = grab_grid(c)
    return {"ok": True, "hash": dhash(w, h, rgb)}


def cmd_wait(cfg, args):
    t0 = time.monotonic()
    first = None
    last = None
    while time.monotonic() - t0 < args.timeout:
        try:
            with Conn(cfg["host"], cfg["port"], timeout=10) as c:
                w, h, rgb = grab_grid(c)
            st = classify(w, h, rgb)
            hsh = dhash(w, h, rgb)
            last = dict(st, hash=hsh)
            first = first or hsh
            if args.screen and st["screen"] == args.screen and (args.tile is None or st["tile"] == args.tile):
                return {"ok": True, "matched": "screen", **last, "s": round(time.monotonic() - t0, 1)}
            if args.hash and hamming(hsh, args.hash) <= args.max_dist:
                return {"ok": True, "matched": "hash", **last, "s": round(time.monotonic() - t0, 1)}
            if args.change and hamming(hsh, first) > args.max_dist:
                return {"ok": True, "matched": "change", **last, "s": round(time.monotonic() - t0, 1)}
        except SwkitError:
            pass
        time.sleep(args.interval)
    raise SwkitError("wait timeout", EXIT_TIMEOUT, last=last)


def cmd_press(cfg, args):
    check_alert(cfg, args)
    check_lease(cfg, args)
    with Conn(cfg["host"], cfg["port"]) as c:
        if args.with_held:
            hold_click(c, args.with_held, args.button, args.hold or 500)
        else:
            press(c, args.button, args.hold, args.times, args.gap)
    return {"ok": True, "button": args.button.upper(), "note": "processed by sys-botbase; no HID acknowledgement, verify with a screenshot"}


def cmd_stick(cfg, args):
    check_alert(cfg, args)
    check_lease(cfg, args)
    side = args.side.upper()
    for v in (args.x, args.y):
        if not -32768 <= v <= 32767:
            raise SwkitError("stick values -32768..32767", EXIT_USAGE)
    with Conn(cfg["host"], cfg["port"]) as c:
        c.send(f"setStick {side} {args.x} {args.y}")
        try:
            time.sleep(args.ms / 1000)
        finally:
            c.send(f"setStick {side} 0 0")
        c.query("getVersion")
    return {"ok": True}


def cmd_touch(cfg, args):
    check_alert(cfg, args)
    check_lease(cfg, args)
    pts = args.coords
    if len(pts) < 2 or len(pts) % 2 or any(not (0 <= x < 1280 and 0 <= y < 720) for x, y in zip(pts[::2], pts[1::2])):
        raise SwkitError("touch needs x y pairs inside 1280x720", EXIT_USAGE)
    with Conn(cfg["host"], cfg["port"]) as c:
        c.send(("touch " if len(pts) == 2 else "touchDraw ") + " ".join(map(str, pts)))
        c.query("getVersion")
    return {"ok": True}


def cmd_ls(cfg, args):
    with Conn(cfg["host"], cfg["port"]) as c:
        c.send(f"fileList {sd_path(args.path)}" if args.path else "fileList")
        entries = []
        while True:
            ln = c.line(timeout=10)
            if ln.startswith("ERR"):
                raise SwkitError(ln)
            if ln.startswith("END"):
                break
            kind, size, name = ln.split(" ", 2)
            entries.append({"name": name, "dir": kind == "D", "size": None if size == "-" else int(size)})
    return {"ok": True, "path": args.path, "entries": entries}


def remote_get(c, path) -> bytes:
    c.send(f"fileGet {sd_path(path)}")
    hdr = c.line(timeout=10)
    if not hdr.startswith("FILE "):
        raise SwkitError(hdr or "fileGet not supported")
    return c.exact(int(hdr.split()[1]), timeout=120)


def cmd_get(cfg, args):
    with Conn(cfg["host"], cfg["port"], timeout=20) as c:
        data = remote_get(c, args.remote)
    p = Path(args.local)
    if p.is_dir():
        p = p / Path(args.remote).name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return {"ok": True, "file": str(p.resolve()), "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def _kv(ln: str) -> dict:
    out = {}
    for tok in ln.split()[1:]:
        if "=" in tok:
            k, v = tok.split("=", 1)
            out[k] = int(v) if v.lstrip("-").isdigit() else v
    return out


def sd_path(p: str) -> str:
    """Validate an SD path for the line protocol (the sysmodule splits on spaces; 0.3.2 closes the connection on a bad filePut)."""
    if any(ch.isspace() or ord(ch) < 32 for ch in p) or ".." in p or ":" in p or "\\" in p or p.startswith("/"):
        raise SwkitError(f"invalid SD path {p!r}: relative to sdmc:/, no spaces, '..', ':' or '\\\\'", EXIT_USAGE)
    return p


def remote_put(c, src, remote: str, force=False) -> dict:
    """Upload bytes or a local file path (streamed in 1 MiB chunks). Returns the device's timing fields (0.3.1+)."""
    size = len(src) if isinstance(src, (bytes, bytearray)) else Path(src).stat().st_size
    c.send(f"filePut {sd_path(remote)} {size}" + (" force" if force else ""), fence=False)
    if isinstance(src, (bytes, bytearray)):
        c.s.sendall(src)
    else:
        with open(src, "rb") as f:
            while True:
                chunk = f.read(1 << 20)
                if not chunk:
                    break
                c.s.sendall(chunk)
    c.send("", fence=False)
    ln = c.line(timeout=max(20, size / 100_000))
    if not ln.startswith("OK"):
        raise SwkitError(ln or "filePut not supported")
    return _kv(ln)


def cmd_put(cfg, args):
    check_lease(cfg, args)
    size = Path(args.local).stat().st_size
    remote = args.remote.rstrip("/") + "/" + Path(args.local).name if args.remote.endswith("/") else args.remote
    t = time.perf_counter()
    with Conn(cfg["host"], cfg["port"], timeout=30) as c:
        dev = remote_put(c, args.local, remote, args.force)
    s = time.perf_counter() - t
    out = {"ok": True, "remote": remote, "bytes": size, "s": round(s, 2), "mb_s": round(size / 1e6 / max(s, 1e-6), 2)}
    if dev:
        out["device"] = dev
    return out


def _remote_sizes(c, d: str) -> dict:
    """name -> size for files in remote dir d ({} if it does not exist)."""
    c.send(f"fileList {d}" if d else "fileList")
    out = {}
    while True:
        ln = c.line(timeout=10)
        if ln.startswith("ERR"):
            return {}
        if ln.startswith("END"):
            return out
        kind, size, name = ln.split(" ", 2)
        if kind == "F":
            out[name] = int(size)


def _has_filehash(c) -> bool:
    c.send("fileHash")          # 0.3.1+: immediate "ERR fileHash ..." usage line; older builds: no reply
    try:
        return c.line(timeout=1.5).startswith("ERR fileHash")
    except SwkitError:
        c.drain()
        return False


def _remote_hashes(c, paths, sizes) -> dict:
    """path -> sha256 hex (None if missing), batched so each command line stays well under the 22 KB line limit."""
    out, batch, blen = {}, [], 0

    def flush():
        if not batch:
            return
        c.send("fileHash " + " ".join(batch))
        t = 10 + sum(sizes[p] for p in batch) / 10e6          # device hashes at > 20 MB/s
        for _ in batch:
            h, _sz, p = c.line(timeout=t).split(" ", 2)
            out[p] = None if h == "-" else h
        c.line(timeout=t)                                     # END
        batch.clear()

    for p in paths:
        if blen + len(p) > 12000:
            flush()
            blen = 0
        batch.append(p)
        blen += len(p) + 1
    flush()
    return out


def cmd_sync(cfg, args):
    """Mirror a local folder to an SD folder: upload only files whose size or SHA-256 differs. One connection."""
    check_lease(cfg, args)
    root = Path(args.local)
    if not root.is_dir():
        raise SwkitError(f"not a folder: {root}", EXIT_USAGE)
    base = args.remote.strip("/")
    files, bad = {}, []
    for p in sorted(root.rglob("*")):
        if p.is_file() and not p.is_symlink():
            rel = p.relative_to(root).as_posix()
            if any(ch in rel for ch in " \t:\\") or ".." in rel:
                bad.append(rel)
            else:
                files[f"{base}/{rel}" if base else rel] = p
    if bad:
        raise SwkitError("file names with spaces, ':', '\\' or '..' cannot be sent over the line protocol", EXIT_USAGE, files=bad[:20])
    t0 = time.perf_counter()
    up, same, sent = [], 0, 0
    with Conn(cfg["host"], cfg["port"], timeout=30) as c:
        remote = {}
        for d in sorted({r.rsplit("/", 1)[0] if "/" in r else "" for r in files}):
            for name, size in _remote_sizes(c, d).items():
                remote[f"{d}/{name}" if d else name] = size
        lsize = {r: p.stat().st_size for r, p in files.items()}
        cand = [r for r in files if remote.get(r) == lsize[r]]
        need = [r for r in files if remote.get(r) != lsize[r]]
        hashed, mode = 0.0, "size"
        if cand and not args.size_only and _has_filehash(c):   # old sysmodules: size-only comparison
            mode = "sha256"
            th = time.perf_counter()
            rh = _remote_hashes(c, cand, lsize)
            hashed = time.perf_counter() - th
            for r in cand:
                h = hashlib.sha256()
                with open(files[r], "rb") as f:
                    for chunk in iter(lambda: f.read(1 << 20), b""):
                        h.update(chunk)
                if rh.get(r) == h.hexdigest():
                    same += 1
                else:
                    need.append(r)
        else:
            same = len(cand)
        if not args.dry:
            for r in sorted(need):
                remote_put(c, files[r], r, args.force)
                up.append(r)
                sent += lsize[r]
    s = time.perf_counter() - t0
    out = {"ok": True, "remote": base, "files": len(files), "unchanged": same, "compare": mode,
           "bytes": sent, "s": round(s, 2), "hash_s": round(hashed, 2), "mb_s": round(sent / 1e6 / max(s, 1e-6), 2) if sent else None}
    out["would_upload" if args.dry else "uploaded"] = sorted(need) if args.dry else up
    return out


def cmd_rm(cfg, args):
    check_lease(cfg, args)
    with Conn(cfg["host"], cfg["port"]) as c:
        ln = c.query(f"fileDel {sd_path(args.remote)}" + (" force" if args.force else ""))
    if not ln.startswith("OK"):
        raise SwkitError(ln)
    return {"ok": True, "removed": args.remote}


def cmd_crashes(cfg, args):
    d = "atmosphere/crash_reports"
    with Conn(cfg["host"], cfg["port"], timeout=20) as c:
        c.send(f"fileList {d}")
        files = []
        while True:
            ln = c.line(timeout=10)
            if ln.startswith("ERR"):
                return {"ok": True, "reports": [], "note": ln}
            if ln.startswith("END"):
                break
            kind, size, name = ln.split(" ", 2)
            if kind == "F" and name.endswith(".log"):
                files.append({"name": name, "size": int(size)})
        files.sort(key=lambda f: f["name"], reverse=True)   # names start with a timestamp
        files = files[:args.newest]
        if args.fetch:
            Path(args.fetch).mkdir(parents=True, exist_ok=True)
            for f in files:
                data = remote_get(c, f"{d}/{f['name']}")
                (Path(args.fetch) / f["name"]).write_bytes(data)
                f["file"] = str((Path(args.fetch) / f["name"]).resolve())
    return {"ok": True, "reports": files}


def cmd_lease(cfg, args):
    if args.action == "take":
        return {"ok": True, "lease": take_lease(cfg, args.tag, args.minutes, args.force)}
    if args.action == "release":
        return {"ok": True, "released": release_lease(cfg, args.force)}
    cur = read_lease(cfg)
    return {"ok": True, "lease": cur, "me": owner()}


def cmd_alert(cfg, args):
    p = alert_path(cfg)
    if args.clear:
        existed = p.exists()
        p.unlink(missing_ok=True)
        return {"ok": True, "cleared": existed}
    return {"ok": True, "alert": p.read_text(encoding="utf-8") if p.exists() else None}


def cmd_reboot(cfg, args):
    check_alert(cfg, args)
    entry = args.entry if args.entry is not None else cfg.get("reboot_entry", 0)
    lst = args.list if args.list is not None else cfg.get("reboot_list", 0)
    kip = args.kipmatch or cfg.get("kipmatch", "")
    hw = args.hw or cfg.get("hw", "")
    take_lease(cfg, "reboot", 20, getattr(args, "ignore_lease", False))
    try:
        with Conn(cfg["host"], cfg["port"]) as c:
            cp = caps(c)
            tid = title_id(c)
        if not cp["kit"]:
            raise SwkitError("this sysmodule has no rebootTo (stock build)", EXIT_REFUSED)
        if tid and not args.allow_title and not args.dry:
            raise SwkitError(f"title {tid} is running; close it first or pass --allow-title", EXIT_REFUSED)
        code, lines = reboot_cmd(cfg, entry, lst, args.dry, args.no_unlock, kip, hw, args.payload)
        out = {"ok": code == 0, "code": code, "lines": lines, "entry": entry, "list": lst}
        if code != 0 or args.dry or args.no_home:
            if code != 0:
                raise SwkitError(f"reboot failed (code {code})", code, **{k: v for k, v in out.items() if k not in ("ok", "code")})
            return out
        frames = args.frames or str(state_dir() / "frames" / f"reboot-{cfg['name']}-{datetime.now():%Y%m%d-%H%M%S}")
        ok, st, hist = to_home(cfg, args.tile if args.tile is not None else cfg.get("tile", 0), args.any_home,
                               not args.no_unlock, args.home_timeout, frames, not args.no_script_presses)
        out.update(home=ok, screen=st, history=hist, frames=frames)
        if not ok:
            out["alert"] = write_alert(cfg, f"after reboot: {st.get('reason', st)}", frames)
            raise SwkitError("console back but not on HOME", 7, **out)
        alert_path(cfg).unlink(missing_ok=True)
        return out
    finally:
        try:
            release_lease(cfg)
        except SwkitError:
            pass


def cmd_recover(cfg, args):
    check_lease(cfg, args)
    with Conn(cfg["host"], cfg["port"]) as c:
        tid = title_id(c)
    steps = ["HOME"] if tid else ["PLUS", "B", "B", "HOME"]
    tried = []
    for b in [None] + steps:
        with Conn(cfg["host"], cfg["port"], timeout=20) as c:
            if b:
                press(c, b)
                tried.append(b)
            for _ in range(3 if b else 1):
                try:
                    st = classify(*jpegdc.decode(grab_jpeg(c)))
                    return {"ok": True, "pressed": tried, **st}
                except (SwkitError, jpegdc.JpegError):
                    time.sleep(2)
    raise SwkitError("capture still failing", EXIT_ERR, pressed=tried)


def find_nxlink():
    if os.environ.get("NXLINK"):
        return os.environ["NXLINK"]
    for n in ("nxlink", "nxlink.exe"):
        for d in os.environ.get("PATH", "").split(os.pathsep):
            if d and Path(d, n).is_file():
                return str(Path(d, n))
    dkp = os.environ.get("DEVKITPRO", "/opt/devkitpro")
    for n in ("nxlink", "nxlink.exe"):
        p = Path(dkp) / "tools" / "bin" / n
        if p.is_file():
            return str(p)
    raise SwkitError("nxlink not found (install devkitPro switch-tools, or set NXLINK)", EXIT_USAGE)


def close_title(c):
    """HOME -> X -> verify close dialog -> A. Returns True when no title runs afterwards."""
    press(c, "HOME")
    time.sleep(1.5)
    press(c, "X")
    time.sleep(1.0)
    st = classify(*grab_grid(c))
    if st["screen"] != "dialog":
        press(c, "B")
        raise SwkitError(f"close dialog not seen after HOME, X (screen {st['screen']}); pressed B", EXIT_REFUSED)
    press(c, "A")
    for _ in range(10):
        time.sleep(1)
        if not title_id(c):
            return True
    return False


def ensure_hbmenu(cfg, args, c):
    """Bring hbmenu (application mode, title override) to the front. Returns the screen dict."""
    tile = args.tile if args.tile is not None else cfg.get("tile", 0)
    st = classify(*grab_grid(c))
    if st["screen"] == "hbmenu":
        return st
    tid = title_id(c)
    if tid and st["screen"] != "home":
        if not args.close:
            raise SwkitError(f"title {tid} is running (screen {st['screen']}); pass --close to close it", EXIT_REFUSED)
        close_title(c)
        time.sleep(2)
        st = classify(*grab_grid(c))
    if st["screen"] != "home":
        raise SwkitError(f"not on HOME (screen {st['screen']}); refusing to navigate blind", EXIT_REFUSED, screen=st)
    if st["tile"] != tile:
        raise SwkitError(f"HOME tile {st['tile']} selected, need {tile}; select it by hand or set 'tile' in consoles.json",
                         EXIT_REFUSED, screen=st)
    if title_id(c):
        if not args.close:
            raise SwkitError("a title is suspended; pass --close to close it", EXIT_REFUSED)
        close_title(c)
        time.sleep(2)
    hold_click(c, "R", "A", 2000)
    for _ in range(20):
        time.sleep(1.5)
        st = classify(*grab_grid(c))
        if st["screen"] == "hbmenu":
            return st
        if st["screen"] == "picker":
            hold_click(c, "R", "A", 2000)
    raise SwkitError(f"hbmenu did not appear (screen {st['screen']})", EXIT_TIMEOUT, screen=st)


def cmd_run(cfg, args):
    check_alert(cfg, args)
    nro = Path(args.nro)
    if not nro.is_file():
        raise SwkitError(f"{nro} not found", EXIT_USAGE)
    nx = find_nxlink()
    take_lease(cfg, f"run {nro.name}", max(30, int(args.timeout / 60) + 10), getattr(args, "ignore_lease", False))
    run_dir = Path(args.out or (state_dir() / "runs" / f"{nro.stem}-{datetime.now():%Y%m%d-%H%M%S}"))
    run_dir.mkdir(parents=True, exist_ok=True)
    try:
        with Conn(cfg["host"], cfg["port"], timeout=20) as c:
            ensure_hbmenu(cfg, args, c)
            press(c, "Y")
            time.sleep(1.0)
            st = classify(*grab_grid(c))
            if st["screen"] != "dialog":
                raise SwkitError(f"NetLoader dialog not seen after Y (screen {st['screen']})", EXIT_REFUSED)
        logf = run_dir / "stdio.log"
        cmd = [nx, "-a", cfg["host"]] + ([] if args.no_stdio else ["-s"]) + [str(nro)] + list(args.nro_args)
        log("running", " ".join(cmd))
        t0 = time.monotonic()
        shots = []
        with open(logf, "wb") as lf:
            p = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT)
            next_shot = t0 + args.shot_every if args.shot_every else None
            while p.poll() is None and time.monotonic() - t0 < args.timeout:
                time.sleep(0.5)
                if next_shot and time.monotonic() >= next_shot:
                    next_shot += args.shot_every
                    try:
                        with Conn(cfg["host"], cfg["port"], timeout=20) as c:
                            jpg = grab_jpeg(c)
                        f = run_dir / f"shot-{int(time.monotonic() - t0):05d}.jpg"
                        f.write_bytes(jpg)
                        shots.append(str(f))
                    except SwkitError as e:
                        log("screenshot failed:", e)
            timed_out = p.poll() is None
            if timed_out:
                p.terminate()
                try:
                    p.wait(5)
                except subprocess.TimeoutExpired:
                    p.kill()
        text = logf.read_text(encoding="utf-8", errors="replace")
        return {"ok": not timed_out or args.timeout_ok, "timed_out": timed_out, "exit": p.returncode, "s": round(time.monotonic() - t0, 1),
                "log": str(logf.resolve()), "log_tail": text.splitlines()[-15:], "shots": shots,
                "stdio_bind_failed": "Only one usage" in text or "Address already in use" in text}
    finally:
        try:
            release_lease(cfg)
        except SwkitError:
            pass


def cmd_close(cfg, args):
    check_alert(cfg, args)
    check_lease(cfg, args)
    with Conn(cfg["host"], cfg["port"], timeout=20) as c:
        tid = title_id(c)
        if not tid:
            return {"ok": True, "closed": None, "note": "no title running"}
        ok = close_title(c)
        st = classify(*grab_grid(c))
    if not ok:
        raise SwkitError(f"title {tid} still running after close", EXIT_ERR, screen=st)
    return {"ok": True, "closed": tid, **st}


def cmd_install(cfg, args):
    check_alert(cfg, args)
    data = Path(args.nsp).read_bytes()
    if data[:4] != b"PFS0" or len(data) < 0x1000:   # a wrong file here = no sysmodule (and no remote access) after the reboot
        raise SwkitError("not an ExeFS PFS0 image (expected the built .nsp / exefs.nsp)", EXIT_USAGE)
    remote = f"atmosphere/contents/{SYSBOTBASE_TID}/exefs.nsp"
    take_lease(cfg, "install", 20, getattr(args, "ignore_lease", False))
    try:
        with Conn(cfg["host"], cfg["port"], timeout=30) as c:
            cp = caps(c)
            if not cp["kit"]:
                raise SwkitError("the running sysmodule has no filePut; install by copying sd/ to the SD card", EXIT_REFUSED)
            remote_put(c, data, remote, force=True)
            back = remote_get(c, remote)
        if hashlib.sha256(back).digest() != hashlib.sha256(data).digest():
            raise SwkitError("read-back mismatch after install")
        out = {"ok": True, "remote": remote, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest().upper(),
               "note": "takes effect after a reboot"}
    finally:
        try:
            release_lease(cfg)
        except SwkitError:
            pass
    if args.reboot:
        out["reboot"] = cmd_reboot(cfg, argparse.Namespace(**{**vars(args), "dry": False}))
    return out


def cmd_bench(cfg, args):
    res = {}
    with Conn(cfg["host"], cfg["port"], timeout=20) as c:
        cp = caps(c)
        def t(name, fn, n=args.reps):
            ms = []
            for _ in range(n):
                s = time.perf_counter()
                fn()
                ms.append((time.perf_counter() - s) * 1000)
            ms.sort()
            res[name] = {"median_ms": round(ms[len(ms) // 2], 1), "min_ms": round(ms[0], 1)}
        t("getVersion", lambda: c.query("getVersion"))
        t("getTitleID", lambda: title_id(c))
        t("shot", lambda: grab_jpeg(c, cp["kit"]))
        t("grid", lambda: grab_grid(c, cp["kit"]))
        if cp["kit"] and "screenGrid" not in _NO_EXT:
            res["screenTiming"] = parse_kv(c.query("screenTiming"))
    return {"ok": True, "kit": cp["kit"], "results": res}


# ---------------------------------------------------------------- CLI

def build_parser():
    ap = argparse.ArgumentParser(prog="swkit", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--console", help="console name from consoles.json ($SWITCH_CONSOLE)")
    ap.add_argument("--host", help="console IP/hostname ($SWITCH_HOST)")
    ap.add_argument("--port", type=int)
    ap.add_argument("--ignore-lease", action="store_true", help="act even if another owner holds the lease (ask first!)")
    ap.add_argument("--ignore-alert", action="store_true", help="act even if an ALERT file exists")
    ap.add_argument("--version", action="version", version=VERSION)
    sp = ap.add_subparsers(dest="cmd", required=True)
    sp.add_parser("info", help="version, build features, running title, sysinfo, lease/alert state")
    sp.add_parser("sysinfo", help="firmware, Atmosphere, hw, battery, perf mode, temperature, heap")
    p = sp.add_parser("shot", help="save a JPEG screenshot")
    p.add_argument("output")
    p = sp.add_parser("grid", help="160x90 block-colour grid (PNG or raw RGB)")
    p.add_argument("output", nargs="?")
    p.add_argument("--scale", type=int, default=4)
    p = sp.add_parser("pixel", help="block colour at x y [x y ...] (1280x720 coordinates, 8 px resolution)")
    p.add_argument("coords", type=int, nargs="+")
    p = sp.add_parser("screen", help="classify the current screen (home/tile, hbmenu, dialog, start, picker, dark, other)")
    p.add_argument("--output", help="also save the grid as PNG")
    sp.add_parser("hash", help="64-bit difference hash of the screen")
    p = sp.add_parser("wait", help="wait for a screen class, a hash match, or any change")
    p.add_argument("--screen")
    p.add_argument("--tile", type=int)
    p.add_argument("--hash")
    p.add_argument("--change", action="store_true")
    p.add_argument("--max-dist", type=int, default=6)
    p.add_argument("--timeout", type=float, default=30)
    p.add_argument("--interval", type=float, default=0.5)
    p = sp.add_parser("press", help="click / hold a button (optionally while holding another)")
    p.add_argument("button", type=str.upper, choices=BUTTONS)
    p.add_argument("--hold", type=int, default=0, help="hold time in ms")
    p.add_argument("--times", type=int, default=1)
    p.add_argument("--gap", type=int, default=150, help="ms between repeated presses")
    p.add_argument("--with-held", type=str.upper, choices=BUTTONS, help="hold this button while clicking (e.g. R for R+A)")
    p = sp.add_parser("stick", help="hold a stick position, then re-centre")
    p.add_argument("side", type=str.upper, choices=("LEFT", "RIGHT"))
    p.add_argument("x", type=int)
    p.add_argument("y", type=int)
    p.add_argument("--ms", type=int, default=500)
    p = sp.add_parser("touch", help="tap (x y) or draw a path (x1 y1 x2 y2 ...)")
    p.add_argument("coords", type=int, nargs="+")
    p = sp.add_parser("ls", help="list an SD directory (relative to sdmc:/)")
    p.add_argument("path", nargs="?", default="")
    p = sp.add_parser("get", help="download an SD file")
    p.add_argument("remote")
    p.add_argument("local")
    p = sp.add_parser("put", help="upload a file to the SD card (atomic rename)")
    p.add_argument("local")
    p.add_argument("remote", help="destination path; ending in / keeps the file name")
    p.add_argument("--force", action="store_true", help="allow atmosphere/, bootloader/, Nintendo/, emummc/")
    p = sp.add_parser("sync", help="mirror a local folder to an SD folder (uploads only changed files; SHA-256 on 0.3.1+)")
    p.add_argument("local")
    p.add_argument("remote", help="SD folder, e.g. switch/mygame")
    p.add_argument("--size-only", action="store_true", help="compare sizes only (skip on-console hashing)")
    p.add_argument("--dry", action="store_true", help="list what would be uploaded")
    p.add_argument("--force", action="store_true", help="allow protected folders")
    p = sp.add_parser("rm", help="delete an SD file")
    p.add_argument("remote")
    p.add_argument("--force", action="store_true")
    p = sp.add_parser("crashes", help="list (and fetch) the newest Atmosphere crash reports")
    p.add_argument("--newest", type=int, default=5)
    p.add_argument("--fetch", help="download them into this folder")
    p = sp.add_parser("lease", help="show / take / release the console lease")
    p.add_argument("action", choices=("show", "take", "release"), nargs="?", default="show")
    p.add_argument("--tag", default="manual")
    p.add_argument("--minutes", type=int, default=30)
    p.add_argument("--force", action="store_true")
    p = sp.add_parser("alert", help="show or clear the ALERT file")
    p.add_argument("--clear", action="store_true")

    def reboot_opts(p):
        p.add_argument("--entry", type=int, help="hekate entry (consoles.json reboot_entry; Erista 0 = plain reboot)")
        p.add_argument("--list", type=int, help="0 = hekate_ipl.ini, 1 = ini/ folder")
        p.add_argument("--kipmatch", default="")
        p.add_argument("--hw", default="", choices=("", "erista", "mariko"))
        p.add_argument("--payload", action="store_true")
        p.add_argument("--no-unlock", action="store_true")
        p.add_argument("--no-home", action="store_true", help="don't wait for / drive to HOME afterwards")
        p.add_argument("--no-script-presses", action="store_true", help="never press anything after the reboot (tests the sysmodule unlock)")
        p.add_argument("--tile", type=int)
        p.add_argument("--any-home", action="store_true")
        p.add_argument("--allow-title", action="store_true")
        p.add_argument("--home-timeout", type=float, default=240)
        p.add_argument("--frames", help="folder for the post-reboot frames")
    p = sp.add_parser("reboot", help="rebootTo + verify (uptime) + back to HOME")
    reboot_opts(p)
    p.add_argument("--dry", action="store_true")
    p = sp.add_parser("recover", help="restore screenshots when a library applet blocks capture")
    p = sp.add_parser("run", help="launch an NRO: HOME -> hbmenu (R+A) -> NetLoader -> nxlink, log stdio")
    p.add_argument("nro")
    p.add_argument("nro_args", nargs="*")
    p.add_argument("--tile", type=int)
    p.add_argument("--close", action="store_true", help="close a running title first (HOME, X, verified dialog, A)")
    p.add_argument("--timeout", type=float, default=300)
    p.add_argument("--timeout-ok", action="store_true", help="a timeout is not an error (long-running apps)")
    p.add_argument("--shot-every", type=float, default=0, help="screenshot every N s")
    p.add_argument("--no-stdio", action="store_true")
    p.add_argument("--out", help="run folder (log, screenshots)")
    sp.add_parser("close", help="close the running title (HOME, X, verified close dialog, A)")
    p = sp.add_parser("install-sysmodule", help="upload an exefs.nsp over the running sys-botbase (needs the kit build)")
    p.add_argument("nsp")
    p.add_argument("--reboot", action="store_true", help="reboot afterwards (uses consoles.json reboot settings)")
    reboot_opts(p)
    p = sp.add_parser("bench", help="measure command latency")
    p.add_argument("--reps", type=int, default=5)
    return ap


COMMANDS = {
    "info": cmd_info, "sysinfo": cmd_sysinfo, "shot": cmd_shot, "grid": cmd_grid, "pixel": cmd_pixel, "screen": cmd_screen,
    "hash": cmd_hash, "wait": cmd_wait, "press": cmd_press, "stick": cmd_stick, "touch": cmd_touch, "ls": cmd_ls,
    "get": cmd_get, "put": cmd_put, "sync": cmd_sync, "rm": cmd_rm, "crashes": cmd_crashes, "lease": cmd_lease, "alert": cmd_alert,
    "reboot": cmd_reboot, "recover": cmd_recover, "run": cmd_run, "close": cmd_close, "install-sysmodule": cmd_install,
    "bench": cmd_bench,
}


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    try:
        cfg = resolve_console(args)
        out = COMMANDS[args.cmd](cfg, args)
        out.setdefault("cmd", args.cmd)
        out.setdefault("console", cfg["name"])
        print(json.dumps(out, default=str))
        return EXIT_OK if out.get("ok", True) else EXIT_ERR
    except SwkitError as e:
        print(json.dumps({"ok": False, "cmd": args.cmd, "error": str(e), "code": e.code, **e.extra}, default=str))
        return e.code
    except KeyboardInterrupt:
        print(json.dumps({"ok": False, "cmd": args.cmd, "error": "interrupted"}))
        return 130
    except Exception as e:   # the JSON contract holds even for unexpected errors (agents parse stdout)
        print(json.dumps({"ok": False, "cmd": args.cmd, "error": f"{type(e).__name__}: {e}"}))
        return EXIT_ERR


if __name__ == "__main__":
    sys.exit(main())
