#!/usr/bin/env python3
"""swkit - drive a Nintendo Switch running sys-botbase from a PC (scripts and AI agents).

Works with the nx-autodev sysmodule (fast screen grid, sysinfo, SD files, remote reboot) and, with
fallbacks, with stock sys-botbase 2.5. Python 3.8+, standard library only. Every command prints ONE JSON
object on stdout; progress goes to stderr.

Console selection: --console NAME (consoles.json) or --host / $SWITCH_HOST.
Run `swkit.py -h` and `swkit.py <command> -h`. Exit codes: 0 ok, 1 error, 2 usage, 3 busy (lease/alert),
4 timeout, 5 refused (unsafe state), 6/7/8/10 reboot outcomes, 9 console unreachable, 11 back after a reboot
but not on HOME (see README).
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

VERSION = "0.4.6"
BUTTONS = ("A B X Y L R ZL ZR PLUS MINUS LSTICK RSTICK DUP DDOWN DLEFT DRIGHT HOME CAPTURE").split()
SYSBOTBASE_TID = "430000000000000B"
EXIT_OK, EXIT_ERR, EXIT_USAGE, EXIT_BUSY, EXIT_TIMEOUT, EXIT_REFUSED = 0, 1, 2, 3, 4, 5
EXIT_UNREACHABLE, EXIT_NOT_HOME = 9, 11
_TOKEN = None          # auth token for the console (--token / $SWITCH_TOKEN / consoles.json "token")
_KIT = {}              # (host, port) -> True (kit sysmodule) / False (stock), decided once per process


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
        return Path(os.environ["LOCALAPPDATA"]) / "nx-autodev"
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "nx-autodev"


def load_consoles() -> dict:
    cands = [os.environ.get("SWITCH_CONSOLES"), "consoles.json",
             str(Path.home() / ".config" / "nx-autodev" / "consoles.json"),
             str(Path.home() / ".config" / "switch-autodev-kit" / "consoles.json")]   # name before 0.4.0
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
            raise SwkitError(f"cannot connect to {host}:{port}: {e}", EXIT_UNREACHABLE)
        try:
            self.s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)   # press/release timing: no Nagle batching
        except OSError:
            pass
        self.buf = b""
        if _TOKEN:
            self.send(f"auth {_TOKEN}")
            try:
                ln = self.line(timeout=3)
            except SwkitError:
                self.close()
                raise SwkitError("auth: no reply (stock sysmodule, or wrong port?)", EXIT_REFUSED)
            if not ln.startswith("OK"):
                self.close()
                raise SwkitError(f"auth refused: {ln}", EXIT_REFUSED)

    @property
    def kit(self) -> bool:
        """True when the kit sysmodule runs (decided once per console and process: rebootCaps has no reply on stock)."""
        key = (self.host, self.port)
        if key not in _KIT:
            self.send("rebootCaps")
            try:
                ln = self.line(timeout=1.5)
                _need_auth(ln)
                _KIT[key] = is_kit_caps(ln)
            except SwkitError as e:
                if e.code == EXIT_REFUSED:
                    raise
                _KIT[key] = False
                self.drain(0.1)
        return _KIT[key]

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


def _need_auth(ln: str):
    if ln.startswith("ERR auth"):
        raise SwkitError("the console requires a token: pass --token, set SWITCH_TOKEN or \"token\" in consoles.json", EXIT_REFUSED)


def is_kit_caps(line: str) -> bool:
    """nx-autodev answers rebootCaps with 'rebootTo 1 ... kit=<version>'. Other forks with a rebootTo command but
    without screenGrid / files (e.g. earlier private builds) answer without kit= and are treated like stock."""
    return line.startswith("rebootTo 1") and " kit=" in line


def caps(conn: Conn) -> dict:
    """Detect build features. rebootCaps is ignored by stock builds (no reply), so a short timeout is used."""
    v = conn.query("getVersion")
    out = {"version": v, "kit": False, "uptime": None, "sysinfo": False}
    conn.send("rebootCaps")
    try:
        ln = conn.line(timeout=1.5)
        _need_auth(ln)
        if is_kit_caps(ln):
            out["kit"] = True
            kv = parse_kv(ln)
            out["uptime"] = kv.get("uptime") if isinstance(kv.get("uptime"), int) else None
            out["kit_version"] = kv.get("kit")
            out["auth"] = kv.get("auth")
            out["memory"] = kv.get("memory")
    except SwkitError as e:
        if e.code == EXIT_REFUSED:
            raise
        conn.drain(0.1)
    _KIT[(conn.host, conn.port)] = out["kit"]
    if out["kit"]:
        conn.send("sysinfo")
        try:
            ln = conn.line(timeout=2.5)
            out["sysinfo"] = ln.startswith("SYSINFO")
        except SwkitError:
            conn.drain(0.1)
    return out


def kit_at_least(conn, want) -> bool:
    """True when the kit sysmodule reports a version >= want (tuple), e.g. (0, 4, 1) for launchTile."""
    if not conn.kit:
        return False
    try:
        v = tuple(int(x) for x in str(caps(conn).get("kit_version") or "0").split("."))
    except ValueError:
        return False
    return v >= tuple(want)


def launch_tile(conn, tile, override=True) -> dict:
    """Sysmodule launchTile (0.4.1+): the console checks HOME + tile itself, holds R (title override) and presses A,
    then waits for the application process. Raises EXIT_REFUSED with the console's reason; nothing is pressed then."""
    r = conn.query(f"launchTile {int(tile)}" + ("" if override else " none"), timeout=15)
    if not r.startswith("OK"):
        raise SwkitError(f"launchTile: {r}", EXIT_REFUSED, reply=r)
    kv = parse_kv(r)
    m = re.search(r"title=([0-9a-fA-F]{16})", r)   # raw: parse_kv would turn an all-digit id into an int
    return {"pid": kv.get("pid"), "title_id": m.group(1).upper() if m else None, "ms": kv.get("ms"),
            "override": bool(kv.get("override")), "picker_presses": kv.get("picker", 0)}


def title_id(conn) -> str | None:
    """Running application id. Kit builds: sysinfo (pminfo only). getTitleID attaches a debugger to the app on every
    call (svcDebugActiveProcess), which briefly suspends it - only used on stock builds."""
    if conn.kit:
        ln = conn.query("sysinfo", timeout=5)
        t = parse_kv(ln).get("title", "") if ln.startswith("SYSINFO") else ""
        t = str(t).upper()
    else:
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
    if kit is None:
        kit = conn.kit
    if kit:
        conn.send("pixelPeekBin")
        hdr = conn.line(timeout=10)          # the regular-screenshot fallback can take ~2 s; no guessing from a short timeout
        if hdr.startswith("JPG "):
            return conn.exact(int(hdr.split()[1]))
        raise SwkitError(f"pixelPeekBin: {hdr} (a library applet in front? try `swkit recover`)")
    h = conn.query("pixelPeek", timeout=20)
    if not h or h.startswith("ERR") or len(h) % 2 or not re.fullmatch(r"[0-9A-Fa-f]+", h):
        raise SwkitError("pixelPeek returned no JPEG (a library applet in front? try `swkit recover`)",
                         reply=h[:80])
    return bytes.fromhex(h)


def grab_grid(conn: Conn, kit=None):
    """(w, h, rgb) 160x90 block colours: sysmodule screenGrid, else PC decode of a pixelPeek JPEG."""
    if kit is None:
        kit = conn.kit
    if kit:
        conn.send("screenGrid")
        hdr = conn.line(timeout=10)
        if hdr.startswith("GRID "):
            _, w, h = hdr.split()
            w, h = int(w), int(h)
            return w, h, conn.exact(w * h * 3)
        raise SwkitError(f"screenGrid: {hdr} (a library applet in front? try `swkit recover`)")
    w, h, rgb = jpegdc.decode(grab_jpeg(conn, kit))
    return w, h, rgb


def classify(w, h, rgb, tile_count=6) -> dict:
    """Classify a 160x90 grid. Screens: dark (display off / black), hbmenu, dialog (dimmed + light box, e.g. NetLoader /
    close prompt), start ("Press A" screen after boot or wake), home (+ selected tile index), lock3 ("press the same
    button three times", Screen Lock on), picker (profile selection), other (a game / app / settings / unknown).
    start / home / tile use the sysmodule's theme-independent rules (screenClass), measured with the Basic White and
    Basic Black themes on HOS 22.5."""
    def px(x, y):
        i = ((min(y, h * 8 - 1) // 8) * w + min(x, w * 8 - 1) // 8) * 3
        return rgb[i], rgb[i + 1], rgb[i + 2]

    def lum(x, y):
        r, g, b = px(x, y)
        return (r * 77 + g * 150 + b * 29) >> 8

    def spread(pts):
        v = [lum(x, y) for x, y in pts]
        return max(v) - min(v), sum(v) // len(v)

    res = {"screen": "other", "tile": None}
    if max(rgb) < 20:
        return dict(res, screen="dark", detail="black")
    top, mid = lum(640, 30), lum(640, 360)
    blue = sum(1 for x in (20, 300, 600, 900) if px(x, 712)[2] - px(x, 712)[0] > 50)
    if blue >= 3:
        return dict(res, screen="dialog" if 100 <= top <= 175 and mid > 200 else "hbmenu")
    ps, pm = spread(((280, 240), (1000, 240), (640, 240), (280, 410), (1000, 410)))
    if ps <= 4 and abs(pm - top) >= 25:   # uniform centre panel over a dimmed screen (Sleep / power dialog, both themes)
        return dict(res, screen="dialog")
    ks, km = spread(((100, 340), (1200, 340), (100, 620), (1200, 620), (400, 450), (1000, 450)))
    ns, nm = spread(((300, 389), (640, 389), (1000, 389)))
    if ks <= 4 and ns <= 4 and abs(nm - km) >= 12 and abs(spread(((640, 30), (900, 250), (1200, 120)))[1] - km) >= 20:
        return dict(res, screen="picker")   # "Who is using the software?": lower panel + separator over a blurred top (both themes)
    ls, lm = spread(((16, 40), (16, 300), (16, 600), (368, 300), (368, 40)))
    rs, rm = spread(((500, 150), (1100, 200), (500, 500), (1100, 520), (640, 250)))
    if ls <= 6 and rs <= 6 and rm - lm >= 15 and abs(lum(820, 340) - rm) >= 80:
        return dict(res, screen="start")
    bg = lum(640, 30)
    topdev = max(abs(lum(x, y) - bg) for x, y in ((400, 30), (640, 110), (800, 30)))
    icons = sum(1 for i in range(9) if abs(lum(280 + 90 * i, 544) - bg) >= 10)
    gaps = sum(1 for i in range(8) if abs(lum(325 + 90 * i, 544) - bg) <= 6)
    if topdev <= 8 and icons >= 6 and gaps >= 5:
        res["screen"] = "home"
        for i in range(tile_count):
            x = 235 + 270 * i
            if x >= 1280:
                break
            r, g, b = px(x, 186)
            if g - r >= 30 and b - r >= 30 and g >= 120:
                res["tile"] = i
                break
        return res
    # Screen Lock ("Press the same button three times"; same rule as the sysmodule, measured on a Mariko, Basic White):
    # uniform background, house icon (dark block + light window) inside a ring, three dot outlines at y=652.
    b3s, b3 = spread(((100, 100), (1180, 100), (100, 500), (1180, 500), (400, 346), (880, 346), (640, 200), (640, 30)))
    h3s, h3 = spread(((624, 328), (656, 328), (616, 370), (664, 370)))
    if (b3s <= 4 and h3s <= 10 and abs(h3 - b3) >= 80 and abs(lum(632, 348) - b3) <= 25
            and abs(lum(620, 652) - b3) <= 6 and abs(lum(660, 652) - b3) <= 6
            and all(abs(lum(x, y) - b3) >= 80 for x, y in ((576, 288), (696, 288), (560, 368), (712, 368)))
            and all(abs(lum(x, 652) - b3) >= 25 for x in (600, 640, 680))):
        return dict(res, screen="lock3")
    bot = lum(640, 700)
    if 90 <= top < 195 and mid > 210 and bot > 210:
        return dict(res, screen="picker")
    if 60 <= top <= 175 and mid > 200 and lum(40, 360) < 180:
        return dict(res, screen="dialog")
    if (top + lum(40, 360) + lum(1240, 360) + bot) / 4 < 30:
        return dict(res, screen="dark")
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


class _LeaseMutex:
    """Short critical section around lease read-modify-write (mkdir is atomic on every OS); stale after 10 s."""
    def __init__(self, cfg):
        self.d = lease_path(cfg).with_suffix(".mtx")

    def __enter__(self):
        self.d.parent.mkdir(parents=True, exist_ok=True)
        t0 = time.monotonic()
        while True:
            try:
                self.d.mkdir()
                return self
            except FileExistsError:
                try:
                    if time.time() - self.d.stat().st_mtime > 10:
                        self.d.rmdir()
                        continue
                except OSError:
                    pass
                if time.monotonic() - t0 > 5:
                    raise SwkitError("lease file busy", EXIT_BUSY)
                time.sleep(0.05)

    def __exit__(self, *_):
        try:
            self.d.rmdir()
        except OSError:
            pass


def _write_lease(cfg, d):
    p = lease_path(cfg)
    tmp = p.with_suffix(".tmp%d" % os.getpid())
    tmp.write_text(json.dumps(d), encoding="utf-8")
    os.replace(tmp, p)


def take_lease(cfg, tag="swkit", minutes=30, force=False):
    """Take the lease atomically. Returns the caller's own previous active lease (or None) so that a command that
    takes a short lease can put a longer manual one back afterwards (end_lease)."""
    me = owner()
    with _LeaseMutex(cfg):
        cur = read_lease(cfg)
        if cur and cur["active"] and cur["owner"] != me and not force:
            raise SwkitError(f"console leased by {cur['owner']} (tag {cur.get('tag')}, until {cur['expires']})",
                             EXIT_BUSY, lease=cur)
        prev = cur if (cur and cur["active"] and cur["owner"] == me) else None
        now = datetime.now(timezone.utc)
        exp = now + timedelta(minutes=minutes)
        if prev and datetime.fromisoformat(prev["expires"]) > exp:
            exp = datetime.fromisoformat(prev["expires"])
        _write_lease(cfg, {"owner": me, "tag": tag, "acquired": now.isoformat(), "expires": exp.isoformat()})
    return prev


def end_lease(cfg, prev):
    """Undo take_lease: restore the caller's previous lease, else release."""
    try:
        if prev:
            with _LeaseMutex(cfg):
                _write_lease(cfg, {k: prev[k] for k in ("owner", "tag", "acquired", "expires") if k in prev})
        else:
            release_lease(cfg)
    except SwkitError:
        pass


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

def reboot_cmd(cfg, entry, lst, dry=False, nounlock=False, kipmatch="", hw="", payload=False, back_wait=240.0,
               nandany=False, chainok=False):
    """rebootTo; returns (code, lines). 0 confirmed, 10 guard (NAND / stock / kip / reboot chain), 5 aborted, 6 not back, 7 never went down, 8 no uptime reset."""
    host, port = cfg["host"], cfg["port"]
    cmd = (f"rebootTo {entry} {lst}" + (" dry" if dry else "") + (" nounlock" if nounlock else "")
           + (" payload" if payload else "") + (f" kipmatch={kipmatch}" if kipmatch else "") + (f" hw={hw}" if hw else "")
           + (" nandany" if nandany else "") + (" chainok" if chainok else ""))
    s = socket.create_connection((host, port), timeout=5)
    out = []
    try:
        s.settimeout(2.0)
        if _TOKEN:   # raw socket (the reply stream is read line by line below): authenticate like Conn does
            s.sendall(f"auth {_TOKEN}\r\n".encode("ascii"))
            try:
                r = s.recv(256).decode("ascii", "replace")
            except socket.timeout:
                r = ""
            if not r.startswith("OK"):
                raise SwkitError(f"auth refused: {r.strip() or 'no reply'}", EXIT_REFUSED)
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
                if (("GUARD:" in ln and "GUARD ok" not in ln) or "CHAIN:" in ln or "no reboot" in ln or "aborting" in ln or "dry:" in ln
                        or "rebooting" in ln):
                    done = True
        txt = "\n".join(out)
        if any(("GUARD:" in l and "GUARD ok" not in l) or "CHAIN:" in l for l in out):
            return 10, out
        if "aborting" in txt or "no reboot" in txt or "failed rc=" in txt or "usage:" in txt:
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
    """After a reboot: get to HOME. ZR only on 'start' frames, ZR x3 once on 'lock3', R+A on 'picker', HOME to wake 'dark'."""
    t0 = time.monotonic()
    st = {"screen": "none", "tile": None}
    start_seen = home_wrong = None
    n_a = n_home = n_picker = 0
    n_lock = 0
    last_a = last_home = last_lock = 0.0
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
                if scr == "home":   # the tile highlight fades in for ~1-2 s after HOME appears: re-check before failing
                    home_wrong = home_wrong or time.monotonic()
                    if time.monotonic() - home_wrong >= 6:
                        return False, dict(st, reason=f"HOME but tile {st['tile']} selected, wanted {tile} (no blind D-pad)"), hist
                    time.sleep(1)
                    continue
                home_wrong = None
                if not script_presses:
                    pass
                elif scr == "start":
                    start_seen = start_seen or time.monotonic()
                    wait = 8 if (unlock_armed and el < 45) else 0
                    if time.monotonic() - start_seen >= wait and n_a < 8 and time.monotonic() - last_a >= 3:
                        press(c, "ZR")   # unlocks like A, but HOME and dialogs ignore it if the frame was misread
                        n_a += 1
                        last_a = time.monotonic()
                        log(f"start screen: ZR ({n_a})")
                        time.sleep(0.7)
                        continue
                elif scr == "lock3" and n_lock < 3 and time.monotonic() - last_lock >= 3:
                    press(c, "ZR", times=3, gap_ms=300)   # Screen Lock: the same button three times
                    n_lock += 1
                    last_lock = time.monotonic()
                    log(f"Screen Lock: ZR x3 ({n_lock})")
                    time.sleep(1.5)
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
    if not (args.screen or args.hash or args.change):
        raise SwkitError("wait needs --screen, --hash or --change", EXIT_USAGE)
    t0 = time.monotonic()
    first = None
    last = None
    ok_polls = errors = 0
    last_err = None
    while time.monotonic() - t0 < args.timeout:
        try:
            with Conn(cfg["host"], cfg["port"], timeout=10) as c:
                w, h, rgb = grab_grid(c)
            st = classify(w, h, rgb)
            hsh = dhash(w, h, rgb)
            ok_polls += 1
            last = dict(st, hash=hsh)
            first = first or hsh
            if args.screen and st["screen"] == args.screen and (args.tile is None or st["tile"] == args.tile):
                return {"ok": True, "matched": "screen", **last, "s": round(time.monotonic() - t0, 1)}
            if args.hash and hamming(hsh, args.hash) <= args.max_dist:
                return {"ok": True, "matched": "hash", **last, "s": round(time.monotonic() - t0, 1)}
            if args.change and hamming(hsh, first) > args.max_dist:
                return {"ok": True, "matched": "change", **last, "s": round(time.monotonic() - t0, 1)}
        except SwkitError as e:
            errors += 1
            last_err = str(e)
        time.sleep(args.interval)
    if not ok_polls:
        raise SwkitError(f"console unreachable during wait ({last_err})", EXIT_UNREACHABLE, errors=errors)
    raise SwkitError("wait timeout", EXIT_TIMEOUT, last=last, errors=errors)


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
        c.send((f"fileList {sd_path(args.path)}" + (" force" if args.force else "")) if args.path else "fileList")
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


def remote_get(c, path, force=False) -> bytes:
    c.send(f"fileGet {sd_path(path)}" + (" force" if force else ""))
    hdr = c.line(timeout=10)
    if not hdr.startswith("FILE "):
        raise SwkitError(hdr or "fileGet not supported")
    return c.exact(int(hdr.split()[1]), timeout=120)


def cmd_get(cfg, args):
    with Conn(cfg["host"], cfg["port"], timeout=20) as c:
        data = remote_get(c, args.remote, args.force)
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
        take_lease(cfg, args.tag, args.minutes, args.force)
        return {"ok": True, "lease": read_lease(cfg)}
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


def parse_boot_info(lines) -> dict:
    """bootInfo reply -> {"boot": {...}, "entries": [...]}."""
    boot, entries = {}, []
    for ln in lines:
        if ln.startswith("BOOT "):
            boot = parse_kv(ln)
        elif ln.startswith("ENTRY "):
            head, _, name = ln.partition(" name=")
            e = parse_kv(head)
            e["name"] = name
            e["kips"] = [] if e.get("kips") in ("-", None) else str(e["kips"]).split(",")
            entries.append(e)
    return {"boot": boot, "entries": entries}


def plan_reboot(info, entry=None, lst=0, kipmatch="") -> dict:
    """Pick the reboot entry: 'boot the way it booted' (entry 0 = hekate autoboot) when that is safe, else ask the user."""
    b, ents = info["boot"], info["entries"]
    hw, mode = b.get("hw"), b.get("mode")
    warn, question, rec = [], None, None
    chain_ok = True
    if hw == "erista":
        if b.get("reboot_fn") != "payload":
            chain_ok = False
            warn.append(f"atmosphere/config/system_settings.ini power_menu_reboot_function={b.get('reboot_fn')}: a reboot would not "
                        "come back into CFW without a modchip; set it to payload (or chainok if a modchip boots the console)")
        if b.get("reboot_payload") == "none":
            chain_ok = False
            warn.append("atmosphere/reboot_payload.bin is missing: a reboot would boot stock firmware without a modchip; copy "
                        "hekate's payload there (or chainok if a modchip boots the console)")
    usable = [e for e in ents if not e.get("stock") and (mode not in ("sys", "emu") or e.get("nand") == mode)
              and (not kipmatch or any(kipmatch.lower() in k.lower() for k in e["kips"]))]
    ab, abl = b.get("autoboot", -1), b.get("autoboot_list", 0)
    ab_entry = next((e for e in ents if e["n"] == ab and e["list"] == abl), None) if isinstance(ab, int) and ab > 0 else None
    if entry is not None:
        e = next((x for x in ents if x["n"] == entry and x["list"] == lst), None) if entry > 0 else ab_entry
        if entry > 0 and not e:
            question = f"entry {entry} (list {lst}) does not exist; pick one of the listed entries"
        elif e and e not in usable:
            question = f"entry {entry} [{e['name']}] is not usable (stock / other NAND / no matching kip); pick another"
        elif hw == "erista" and entry > 0 and e is not ab_entry:
            question = (f"on an Erista the reboot always lands on hekate's autoboot entry ({ab}); set autoboot={entry} in "
                        "hekate (Nyx: Options) or use entry 0")
        else:
            rec = {"entry": entry, "list": lst}
    elif ab_entry and ab_entry in usable:
        rec = {"entry": 0, "list": 0, "why": f"plain reboot: hekate autoboots [{ab_entry['name']}] ({ab_entry['nand']}MMC, same as now)"}
    elif ab_entry is None and b.get("reboot_payload") == "other" and hw == "erista":
        rec = {"entry": 0, "list": 0, "why": "plain reboot: the reboot payload is not hekate (e.g. fusee) and boots CFW directly"}
    elif hw == "mariko" and len(usable) == 1:
        e = usable[0]
        rec = {"entry": e["n"], "list": e["list"], "why": f"only usable entry [{e['name']}] ({e['nand']}MMC)"}
    elif not usable:
        question = "no hekate entry boots CFW on the NAND that is running now; check bootloader/hekate_ipl.ini"
    elif hw == "erista":
        names = ", ".join(f"{e['n']} [{e['name']}]" for e in usable)
        question = ("hekate has no usable autoboot entry; ask the user to set autoboot in hekate (Nyx: Options) to one of: "
                    f"{names}, then run setup again")
    else:
        names = ", ".join(f"{e['n']}/{e['list']} [{e['name']}]" for e in usable)
        question = f"several entries boot CFW on {mode}MMC; ask the user which one to use ({names}), then: swkit setup --entry N [--list L] --save NAME"
    return {"recommended": rec, "question": question, "warnings": warn, "chain_ok": chain_ok, "usable": usable}


def cmd_setup(cfg, args):
    """First-run helper: read the console's boot setup, pick the reboot entry, optionally save it to consoles.json."""
    with Conn(cfg["host"], cfg["port"], timeout=10) as c:
        if not kit_at_least(c, (0, 4, 2)):
            raise SwkitError("setup needs nx-autodev 0.4.2+ on the console (install-sysmodule first)", EXIT_REFUSED)
        c.send("bootInfo")
        lines = []
        while True:
            ln = c.line(timeout=10)
            lines.append(ln)
            if ln.startswith("END") or ln.startswith("ERR"):
                break
    if lines[-1].startswith("ERR"):
        raise SwkitError(f"bootInfo: {lines[-1]}", EXIT_ERR)
    info = parse_boot_info(lines)
    plan = plan_reboot(info, args.entry, args.list or 0, args.kipmatch)
    out = {"ok": plan["question"] is None and plan["chain_ok"], **info, **plan}
    rec = plan["recommended"]
    if rec:
        code, dl = reboot_cmd(cfg, rec["entry"], rec["list"], dry=True, kipmatch=args.kipmatch, hw=info["boot"].get("hw", ""),
                              chainok=args.chain_ok)
        out["dry_run"] = {"code": code, "lines": dl}
        out["ok"] = out["ok"] and code == 0
    if args.save and rec and out["ok"]:
        path = Path(os.environ.get("SWITCH_CONSOLES") or "consoles.json")
        cons = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        ent = cons.get(args.save, {})
        ent.update(host=cfg["host"], reboot_entry=rec["entry"], reboot_list=rec["list"], hw=info["boot"].get("hw", ""))
        if cfg["port"] != 6000:
            ent["port"] = cfg["port"]
        if args.kipmatch:
            ent["kipmatch"] = args.kipmatch
        if args.chain_ok:
            ent["chainok"] = True
        ent.setdefault("tile", 0)
        cons[args.save] = ent
        path.write_text(json.dumps(cons, indent=2) + "\n", encoding="utf-8")
        out["saved"] = {"file": str(path), "console": args.save, "settings": ent}
    elif args.save:
        out["saved"] = None
    return out


def cmd_reboot(cfg, args):
    check_alert(cfg, args)
    entry = args.entry if args.entry is not None else cfg.get("reboot_entry", 0)
    lst = args.list if args.list is not None else cfg.get("reboot_list", 0)
    kip = args.kipmatch or cfg.get("kipmatch", "")
    hw = args.hw or cfg.get("hw", "")
    prev = take_lease(cfg, "reboot", 20, getattr(args, "ignore_lease", False))
    try:
        with Conn(cfg["host"], cfg["port"]) as c:
            cp = caps(c)
            tid = title_id(c)
        if not cp["kit"]:
            raise SwkitError("this sysmodule has no rebootTo (stock build)", EXIT_REFUSED)
        if tid and not args.allow_title and not args.dry:
            raise SwkitError(f"title {tid} is running; close it first or pass --allow-title", EXIT_REFUSED)
        code, lines = reboot_cmd(cfg, entry, lst, args.dry, args.no_unlock, kip, hw, args.payload,
                                 nandany=args.nand_any, chainok=args.chain_ok or bool(cfg.get("chainok")))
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
            raise SwkitError("console back but not on HOME", EXIT_NOT_HOME, **{k: v for k, v in out.items() if k not in ("ok", "code")})
        alert_path(cfg).unlink(missing_ok=True)
        return out
    finally:
        end_lease(cfg, prev)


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


def find_nxlink() -> list:
    """Command prefix for nxlink ($NXLINK may point at a .py stand-in, used by the offline tests)."""
    if os.environ.get("NXLINK"):
        p = os.environ["NXLINK"]
        return [sys.executable, p] if p.endswith(".py") else [p]
    for n in ("nxlink", "nxlink.exe"):
        for d in os.environ.get("PATH", "").split(os.pathsep):
            if d and Path(d, n).is_file():
                return [str(Path(d, n))]
    dkp = os.environ.get("DEVKITPRO", "/opt/devkitpro")
    for n in ("nxlink", "nxlink.exe"):
        p = Path(dkp) / "tools" / "bin" / n
        if p.is_file():
            return [str(p)]
    raise SwkitError("nxlink not found (install devkitPro switch-tools, or set NXLINK)", EXIT_USAGE)


# ---------------------------------------------------------------- nxlink stdio mux (several consoles / sessions)

def mux_port() -> int:
    return int(os.environ.get("SWITCH_NXMUX_PORT", "28771"))   # libnx's fixed port; override only for tests


def mux_dir() -> Path:
    d = state_dir() / "nxmux"
    d.mkdir(parents=True, exist_ok=True)
    return d


def mux_ping(port=None, timeout=1.0):
    """'NXMUX 1 pid=..' when an nxmux listens on the port, else None."""
    try:
        with socket.create_connection(("127.0.0.1", port or mux_port()), timeout=timeout) as s:
            s.sendall(b"NXMUX?\n")
            s.settimeout(timeout)
            r = s.recv(64).decode("ascii", "replace").strip()
            return r if r.startswith("NXMUX") else None
    except OSError:
        return None


def ensure_mux():
    """Make sure the PC-wide stdio mux runs. Returns (True, info) or (False, reason)."""
    port = mux_port()
    r = mux_ping(port)
    if r:
        return True, r
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:   # same options as nxmux, so TIME_WAIT leftovers are not mistaken for another program
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(("0.0.0.0", port))
    except OSError:
        return False, f"TCP {port} is held by another program (an old-style `nxlink -s`?); app stdio will not be captured"
    finally:
        probe.close()
    cmd = [sys.executable, "-I", str(Path(__file__).resolve().with_name("nxmux.py")), "--dir", str(mux_dir()),
           "--port", str(port)]
    kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "close_fds": True}
    if os.name == "nt":
        kw["creationflags"] = 0x08000000 | 0x00000200   # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    subprocess.Popen(cmd, **kw)
    for _ in range(50):
        time.sleep(0.1)
        r = mux_ping(port, 0.5)
        if r:
            return True, r
    return False, "nxmux did not start (see mux.log in the state folder)"


def cmd_mux(cfg, args):
    port = mux_port()
    if args.action == "stop":
        if not mux_ping(port):
            return {"ok": True, "running": False}
        with socket.create_connection(("127.0.0.1", port), timeout=2) as s:
            s.sendall(b"NXMUX STOP\n")
        for _ in range(30):
            time.sleep(0.1)
            if not mux_ping(port, 0.3):
                return {"ok": True, "running": False, "stopped": True}
        raise SwkitError("nxmux still answers after STOP", EXIT_ERR)
    if args.action == "start":
        ok, info = ensure_mux()
        if not ok:
            raise SwkitError(info, EXIT_ERR)
    d = mux_dir()
    regs = {}
    for f in sorted(d.glob("*.target")):
        ip = f.name[:-len(".target")]
        closed = d / f"{ip}.closed"
        regs[ip] = {"log": f.read_text(encoding="utf-8-sig").strip(), "closed": closed.exists()}
    r = mux_ping(port)
    return {"ok": True, "running": bool(r), "info": r, "port": port, "dir": str(d), "registered": regs}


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
    if kit_at_least(c, (0, 4, 1)):
        try:
            launch_tile(c, tile)   # verified + timed on the console
        except SwkitError as e:
            if "no application started" not in str(e):   # e.g. the profile picker: handled below
                raise
    else:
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
    prev = take_lease(cfg, f"run {nro.name}", max(30, int(args.timeout / 60) + 10), getattr(args, "ignore_lease", False))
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
        mode = "none" if args.no_stdio else args.stdio
        mux_note = None
        target = closed = None
        if mode == "mux":
            ok, info = ensure_mux()
            if ok:
                ip = socket.gethostbyname(cfg["host"])
                target, closed = mux_dir() / f"{ip}.target", mux_dir() / f"{ip}.closed"
                logf.write_bytes(b"")
                if closed.exists():
                    closed.unlink()
                target.write_text(str(logf.resolve()), encoding="utf-8")
            else:
                mux_note = info
                log("stdio mux unavailable:", info)
                mode = "direct"
        # The upload always uses -s (without it nxlink exits before the NRO is fully sent). In mux mode nxlink's own
        # stdio server then fails to bind 28771 (expected) and the stream goes to the mux.
        # --stdio none also uploads with -s and stops nxlink once the upload is done ("starting server").
        cmd = nx + ["-a", cfg["host"], "-s", str(nro)] + list(args.nro_args)
        nxlog = run_dir / "nxlink.log" if mode == "mux" else logf
        log("running", " ".join(cmd), f"(stdio: {mode})")
        t0 = time.monotonic()
        shots = []

        def mux_done():
            try:
                return closed.read_text(encoding="utf-8").strip() == str(logf.resolve())
            except OSError:
                return False

        upload_failed = False
        with open(nxlog, "wb") as lf:
            p = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT)
            next_shot = t0 + args.shot_every if args.shot_every else None
            while time.monotonic() - t0 < args.timeout:
                if mode in ("mux", "none"):
                    sent = "starting server" in nxlog.read_text(encoding="utf-8", errors="replace")
                    if (mode == "mux" and mux_done()) or (mode == "none" and sent):
                        break
                    if p.poll() is not None and not sent:
                        upload_failed = True
                        break
                elif p.poll() is not None:
                    break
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
            if mode == "mux":
                timed_out = not (mux_done() or upload_failed)
            elif mode == "none":
                timed_out = not (upload_failed or "starting server" in nxlog.read_text(encoding="utf-8", errors="replace"))
            else:
                timed_out = p.poll() is None
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(5)
                except subprocess.TimeoutExpired:
                    p.kill()
        if target is not None:
            try:   # unregister, so a later unregistered stream from this console does not land in this log
                if target.read_text(encoding="utf-8-sig").strip() == str(logf.resolve()):
                    target.unlink()
            except OSError:
                pass
        text = logf.read_text(encoding="utf-8", errors="replace") if logf.exists() else ""
        nxtext = nxlog.read_text(encoding="utf-8", errors="replace")
        res = {"timed_out": timed_out, "exit": p.returncode, "s": round(time.monotonic() - t0, 1), "stdio": mode,
               "log": str(logf.resolve()), "log_tail": text.splitlines()[-15:], "shots": shots}
        if mode == "mux":
            res["nxlink_log"] = str(nxlog.resolve())
            res["stdio_connected"] = mux_done() or bool(text)
        else:
            res["stdio_bind_failed"] = "Only one usage" in nxtext or "Address already in use" in nxtext
        if mux_note:
            res["mux_note"] = mux_note
        if upload_failed:
            res["log_tail"] = nxtext.splitlines()[-15:]
            raise SwkitError(f"nxlink upload failed (exit {p.returncode}); see log_tail", EXIT_ERR, **res)
        if timed_out and not args.timeout_ok:
            if mode == "mux" and not text:
                res["hint"] = ("no stdio arrived: the app may not call nxlinkStdio(), or the PC firewall blocks inbound "
                               "TCP 28771 for Python")
            raise SwkitError(f"run timeout after {args.timeout} s", EXIT_TIMEOUT, **res)
        if mode == "direct" and not timed_out and p.returncode != 0:
            raise SwkitError(f"nxlink failed (exit {p.returncode}); see log_tail", EXIT_ERR, **res)
        return {"ok": True, **res}
    finally:
        end_lease(cfg, prev)


def cmd_launch(cfg, args):
    check_alert(cfg, args)
    check_lease(cfg, args)
    tile = args.tile if args.tile is not None else cfg.get("tile", 0)
    with Conn(cfg["host"], cfg["port"], timeout=20) as c:
        if not kit_at_least(c, (0, 4, 1)):
            raise SwkitError("launch needs nx-autodev 0.4.1+ on the console (use `run`, which falls back to R+A)", EXIT_REFUSED)
        res = launch_tile(c, tile, override=not args.no_override)
    return dict({"ok": True, "tile": tile}, **res)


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
    prev = take_lease(cfg, "install", 20, getattr(args, "ignore_lease", False))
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
        end_lease(cfg, prev)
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
    ap.add_argument("--token", help="auth token if the console has config/nx-autodev/token ($SWITCH_TOKEN, consoles.json \"token\")")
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
    p.add_argument("--force", action="store_true", help="allow Nintendo/, emummc/, backup/, config/nx-autodev/")
    p = sp.add_parser("get", help="download an SD file")
    p.add_argument("remote")
    p.add_argument("local")
    p.add_argument("--force", action="store_true", help="allow Nintendo/, emummc/, backup/, config/nx-autodev/")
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
        p.add_argument("--kipmatch", default="", help="opt-in: the target entry must load a kip whose path contains this (e.g. an OC kip)")
        p.add_argument("--nand-any", action="store_true", help="allow a reboot that switches between sysMMC and emuMMC")
        p.add_argument("--chain-ok", action="store_true", help="Erista with a modchip: skip the reboot_payload.bin check (consoles.json \"chainok\")")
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
    p = sp.add_parser("setup", help="first run: read hekate entries / NAND mode / reboot chain, pick the reboot entry (0.4.2+)")
    p.add_argument("--entry", type=int, help="use this hekate entry (0 = plain reboot) instead of the automatic pick")
    p.add_argument("--list", type=int, default=0)
    p.add_argument("--kipmatch", default="", help="only entries loading a kip whose path contains this (e.g. an OC kip)")
    p.add_argument("--chain-ok", action="store_true", help="Erista booted by a modchip: skip the reboot_payload.bin check")
    p.add_argument("--save", metavar="NAME", help="write host + reboot settings to consoles.json under NAME")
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
    p.add_argument("--stdio", choices=("mux", "direct", "none"), default="mux",
                   help="mux (default): shared PC-wide listener, safe with several consoles/sessions; direct: nxlink's own server")
    p.add_argument("--no-stdio", action="store_true", help="same as --stdio none")
    p.add_argument("--out", help="run folder (log, screenshots)")
    p = sp.add_parser("mux", help="PC-wide nxlink stdio listener used by `run`: status | start | stop")
    p.add_argument("action", nargs="?", default="status", choices=("status", "start", "stop"))
    sp.add_parser("close", help="close the running title (HOME, X, verified close dialog, A)")
    p = sp.add_parser("launch", help="launch the HOME tile on the console (0.4.1+): verifies HOME + tile, R held + A -> hbmenu")
    p.add_argument("--tile", type=int, help="tile index 0-5 (default: consoles.json 'tile', else 0)")
    p.add_argument("--no-override", action="store_true", help="plain A: start the game itself instead of hbmenu")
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
    "reboot": cmd_reboot, "recover": cmd_recover, "run": cmd_run, "close": cmd_close, "launch": cmd_launch, "setup": cmd_setup, "install-sysmodule": cmd_install,
    "bench": cmd_bench, "mux": cmd_mux,
}


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    try:
        cfg = {"name": None} if args.cmd == "mux" else resolve_console(args)   # mux is PC-wide, no console
        global _TOKEN
        _TOKEN = args.token or os.environ.get("SWITCH_TOKEN") or cfg.get("token") or None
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
