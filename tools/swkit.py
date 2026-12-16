#!/usr/bin/env python3
"""swkit - drive a Nintendo Switch running the nx-autodev sysmodule from a PC (scripts and AI agents).

Needs the nx-autodev sysmodule (screen grid, sysinfo, SD files, remote reboot, launch, telemetry) on the console.
Python 3.8+, standard library only. Every command prints ONE JSON object on stdout; progress goes to stderr.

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
import shutil
import socket
import subprocess
import sys
import time
import zlib
import struct
import contextlib
import io
import shlex
from datetime import datetime, timedelta, timezone
from pathlib import Path

VERSION = "0.8.10"
MIN_KIT = (0, 6, 3)    # oldest sysmodule build this swkit drives (install-sysmodule / reboot / info / doctor accept any)
BUTTONS = ("A B X Y L R ZL ZR PLUS MINUS LSTICK RSTICK DUP DDOWN DLEFT DRIGHT HOME CAPTURE").split()
KIT_TID = "430000000000000B"
EXIT_OK, EXIT_ERR, EXIT_USAGE, EXIT_BUSY, EXIT_TIMEOUT, EXIT_REFUSED = 0, 1, 2, 3, 4, 5
EXIT_UNREACHABLE, EXIT_NOT_HOME = 9, 11
_TOKEN = None          # auth token for the console (--token / $SWITCH_TOKEN / consoles.json "token")
_KIT = {}              # (host, port) -> caps dict (rebootCaps), read once per process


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
             str(Path.home() / ".config" / "nx-autodev" / "consoles.json")]
    for c in cands:
        if c and Path(c).is_file():
            return json.loads(Path(c).read_text(encoding="utf-8-sig"))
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
    """One TCP connection to the nx-autodev sysmodule. `need` = minimum sysmodule version (checked once per console
    and process via rebootCaps); None skips the check (info / doctor, which report what they find)."""

    def __init__(self, host, port=6000, timeout=10.0, need=MIN_KIT, busy_wait=None):
        # 0.8.5: the kit answers a client over its cap with "ERR busy" (it no longer resets an active client). Retry with
        # backoff for busy_wait seconds (default SWKIT_BUSY_WAIT or 20) before giving up with EXIT_BUSY.
        if busy_wait is None:
            busy_wait = float(os.environ.get("SWKIT_BUSY_WAIT", "20"))
        self._busy_wait, self._need, self._fresh = busy_wait, need, True
        end, pause = time.monotonic() + busy_wait, 0.5
        while True:
            try:
                self._open(host, port, timeout, need)
                return
            except SwkitError as e:
                if e.code != EXIT_BUSY or time.monotonic() + pause > end:
                    raise
                log(f"[swkit] {host}: {e}; retrying in {pause:g} s")
                time.sleep(pause)
                pause = min(pause * 2, 4.0)

    def _open(self, host, port, timeout, need):
        self.host, self.port, self.timeout = host, port, timeout
        try:
            self.s = socket.create_connection((host, port), timeout=timeout)
        except OSError as e:
            raise SwkitError(f"cannot connect to {host}:{port}: {e}", EXIT_UNREACHABLE)
        try:
            self.s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)   # press/release timing: no Nagle batching
        except OSError:
            pass
        self.buf = bytearray()
        try:
            if _TOKEN:
                self.send(f"auth {_TOKEN}")
                try:
                    ln = self.line(timeout=3)
                except SwkitError:
                    raise SwkitError("auth: no reply (not nx-autodev, or wrong port?)", EXIT_REFUSED)
                if not ln.startswith("OK"):
                    raise SwkitError(f"auth refused: {ln}", EXIT_REFUSED)
            if need is not None:
                require_kit(self, need)
        except BaseException:
            self.close()
            raise

    def close(self):
        try:
            self.s.close()
        except OSError:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def send(self, line: str, payload: bytes = b""):
        self.s.settimeout(self.timeout)
        self.s.sendall(line.encode("utf-8") + b"\r\n" + payload)   # 0.6.3: UTF-8 (FAT names are UTF-8)

    def _fill(self, deadline):
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise SwkitError("reply timeout", EXIT_TIMEOUT)
        self.s.settimeout(rem)
        try:
            d = self.s.recv(1 << 18)
        except socket.timeout:
            raise SwkitError("reply timeout", EXIT_TIMEOUT)
        except OSError as e:
            raise SwkitError(f"connection lost: {e}")
        if not d:
            raise SwkitError("connection closed by console")
        self.buf += d

    def line(self, timeout=None, maximum=16 << 20) -> str:
        deadline = time.monotonic() + (timeout or self.timeout)
        while True:
            i = self.buf.find(b"\n")
            if i >= 0:
                break
            if len(self.buf) > maximum:
                raise SwkitError("oversized reply")
            self._fill(deadline)
        ln = bytes(self.buf[:i])
        del self.buf[:i + 1]
        return ln.rstrip(b"\r").decode("utf-8", "replace")

    def exact(self, n, timeout=None) -> bytes:
        deadline = time.monotonic() + (timeout or max(self.timeout, n / 200_000))
        while len(self.buf) < n:
            self._fill(deadline)
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def stream(self, n, sink, idle=30.0, progress=None):
        """Receive exactly n bytes into sink(chunk) without holding them in memory. The timeout is per chunk (no total
        deadline), so any size works as long as data keeps arriving."""
        got = 0
        if self.buf:
            take = bytes(self.buf[:n])
            del self.buf[:len(take)]
            sink(take)
            got = len(take)
        chunk = bytearray(1 << 20)
        view = memoryview(chunk)
        self.s.settimeout(idle)
        while got < n:
            try:
                k = self.s.recv_into(view, min(len(chunk), n - got))
            except socket.timeout:
                raise SwkitError(f"transfer stalled for {idle:g} s after {got} of {n} bytes", EXIT_TIMEOUT, received=got)
            except OSError as e:
                raise SwkitError(f"connection lost after {got} of {n} bytes: {e}", received=got)
            if not k:
                raise SwkitError(f"connection closed after {got} of {n} bytes", received=got)
            sink(view[:k])
            got += k
            if progress:
                progress(got)
        return got

    def _first_line(self, cmd, timeout):
        # 0.8.8: the kit writes "ERR busy" and closes at once; when our command is still unread there, the close is a
        # reset and the busy line can be lost (WinError 10053 / 10054). On a fresh connection that counts as busy.
        try:
            self.send(cmd)
            return self.line(timeout)
        except (OSError, SwkitError) as e:
            if not self._fresh or not ("connection" in str(e).lower() or isinstance(e, OSError)):
                raise
            return f"ERR busy (connection reset: {e})"

    def query(self, cmd, timeout=None) -> str:
        ln = self._first_line(cmd, timeout)
        if ln.startswith("ERR busy") and self._fresh:
            # 0.8.5: the kit refused this connection at accept (cap); without a version check the refusal shows up as
            # the reply to the first command. Reconnect with backoff and resend once the kit has room.
            end, pause = time.monotonic() + self._busy_wait, 0.5
            while ln.startswith("ERR busy") and time.monotonic() + pause <= end:
                log(f"[swkit] {self.host}: {ln}; retrying in {pause:g} s")
                time.sleep(pause)
                pause = min(pause * 2, 4.0)
                self.close()
                self._open(self.host, self.port, self.timeout, None)
                ln = self._first_line(cmd, timeout)
        if ln.startswith("ERR busy"):
            raise SwkitError(f"console busy: {ln}", EXIT_BUSY)
        self._fresh = False
        return ln


def _need_auth(ln: str):
    if ln.startswith("ERR auth"):
        raise SwkitError("the console requires a token: pass --token, set SWITCH_TOKEN or \"token\" in consoles.json", EXIT_REFUSED)


def is_kit_caps(line: str) -> bool:
    """nx-autodev answers rebootCaps with 'rebootTo 1 ... kit=<version>'."""
    return line.startswith("rebootTo 1") and " kit=" in line


def _ver(s) -> tuple:
    try:
        return tuple(int(x) for x in str(s).split("."))
    except ValueError:
        return (0,)


def caps(conn: Conn) -> dict:
    """Sysmodule identity, read once per console and process: {kit, kit_version, ver, uptime, auth, memory, version}.
    Stock sys-botbase and other forks don't answer rebootCaps (or answer without kit=): kit False."""
    key = (conn.host, conn.port)
    if key in _KIT:
        return _KIT[key]
    out = {"kit": False, "kit_version": None, "ver": (0,), "uptime": None, "auth": None, "memory": None, "version": None}
    # 0.6.8: only a real non-kit reply means "not nx-autodev". A timeout, a dropped connection (client cap: a 4th client
    # drops the least recently active one) or a busy reply used to be cached as kit False, so a console busy with
    # another client (clip loop) was reported as "stock sys-botbase". Those now raise EXIT_BUSY and are not cached.
    try:
        ln = conn.query("rebootCaps", timeout=4)   # 0.8.5: query() retries a cap refusal ("ERR busy") on a fresh connection
    except SwkitError as e:
        if e.code == EXIT_BUSY:
            raise
        raise SwkitError(f"console did not answer rebootCaps ({e}); busy with other clients (kit cap: 3 before 0.8.5, 8 since) or a long "
                         f"command? retry", EXIT_BUSY)
    except OSError as e:
        raise SwkitError(f"console did not answer rebootCaps ({e}); busy with other clients (kit cap: 3 before 0.8.5, 8 since) or a long "
                         f"command? retry", EXIT_BUSY)
    _need_auth(ln)
    if ln.startswith("ERR busy"):
        raise SwkitError(f"console busy: {ln}", EXIT_BUSY)
    if is_kit_caps(ln):
        kv = parse_kv(ln)
        out.update(kit=True, kit_version=str(kv.get("kit")), ver=_ver(kv.get("kit")), auth=kv.get("auth"),
                   memory=kv.get("memory"), uptime=kv.get("uptime") if isinstance(kv.get("uptime"), int) else None)
        try:
            out["version"] = conn.query("getVersion")
        except SwkitError:
            pass
    _KIT[key] = out
    return out


def refresh_caps(conn: Conn) -> dict:
    """caps() without the per-process cache (uptime after a reboot)."""
    _KIT.pop((conn.host, conn.port), None)
    return caps(conn)


def require_kit(conn: Conn, need=MIN_KIT):
    cp = caps(conn)
    if not cp["kit"]:
        raise SwkitError("this console does not run the nx-autodev sysmodule (stock sys-botbase or another build): copy "
                         "the release zip's atmosphere/ folder to the SD card and reboot", EXIT_REFUSED)
    if cp["ver"] < tuple(need):
        raise SwkitError(f"nx-autodev {cp['kit_version']} on the console is older than {'.'.join(map(str, need))}: "
                         f"swkit install-sysmodule <exefs.nsp from the release> --reboot", EXIT_REFUSED,
                         kit_version=cp["kit_version"])
    return cp


def focus_state(conn) -> dict | None:
    """0.7.0 `focus`: what is in front of the user, from console state (pdm focus events), not pixels.
    {state: app|home|applet|asleep|none|unknown, app, front}; None when the sysmodule is older than 0.7.0 or doesn't answer."""
    try:
        cp = caps(conn)
        if not cp["kit"] or cp["ver"] < (0, 7, 0):
            return None
        ln = conn.query("focus", timeout=4)
    except (SwkitError, OSError):
        return None
    if not ln.startswith("FOCUS"):
        return None
    kv = parse_kv(ln)
    return {"state": str(kv.get("state", "unknown")), "app": str(kv.get("app", "")).upper(),
            "front": str(kv.get("front", "")).upper()}


def merge_focus(st: dict, focus: dict | None, tid: str | None) -> dict:
    """Decide dialog vs no dialog. With console state (focus) available and a title running, state decides: state=app
    means nothing covers the title, so an image `dialog` (bright game HUD: 0.6.10 GV2 false holds) becomes `other`; a
    system screen in front (home/applet/asleep) over a title the image read as `other` becomes `dialog`. Without
    state (older sysmodule, no answer, state unknown/none) the image classifier decides. `dialog_source` says which."""
    out = dict(st)
    img = st.get("screen")
    usable = focus is not None and focus.get("state") in ("app", "home", "applet", "asleep")
    if focus is not None:
        out["focus"] = focus["state"]
    if not usable or not tid:
        out["dialog_source"] = "image"
        return out
    out["dialog_source"] = "state"
    if focus["state"] == "app":
        if img == "dialog":
            out.update(screen="other", image_screen=img)
    elif img == "other":
        out.update(screen="dialog", image_screen=img)
    return out


def app_tiles(conn) -> list:
    """0.6.8 appTiles: installed titles in ns record order (most recent first; HOME shows them in this order)."""
    r = conn.query("appTiles", timeout=5)
    if not r.startswith("TILES"):
        raise SwkitError(f"appTiles: {r}")
    return [t.upper() for t in r.split()[2:]]


def select_tile(conn, tile) -> int:
    """Move the HOME selection to `tile` with DLEFT / DRIGHT, checking the screen after every press. Returns presses."""
    moves = 0
    for _ in range(12):
        st = classify(*grab_grid(conn))
        if st["screen"] != "home" or st.get("tile") is None:
            raise SwkitError(f"not on HOME with a tile selected (screen {st['screen']}); no input sent", EXIT_NOT_HOME, screen=st)
        if st["tile"] == tile:
            return moves
        press(conn, "DRIGHT" if st["tile"] < tile else "DLEFT")
        moves += 1
        time.sleep(0.35)
    raise SwkitError(f"could not select tile {tile}", EXIT_ERR)


def launch_tile(conn, tile, override=True) -> dict:
    """Sysmodule launchTile: the console checks HOME + tile itself, holds R (title override) and presses A, then waits
    for the application process. Raises EXIT_REFUSED with the console's reason; nothing is pressed then."""
    r = conn.query(f"launchTile {int(tile)}" + ("" if override else " none"), timeout=15)
    if not r.startswith("OK"):
        raise SwkitError(f"launchTile: {r}", EXIT_REFUSED, reply=r)
    kv = parse_kv(r)
    m = re.search(r"title=([0-9a-fA-F]{16})", r)   # raw: parse_kv would turn an all-digit id into an int
    return {"pid": kv.get("pid"), "title_id": m.group(1).upper() if m else None, "ms": kv.get("ms"),
            "override": bool(kv.get("override")), "picker_presses": kv.get("picker", 0)}


def title_id(conn) -> str | None:
    """Running application id from sysinfo (pminfo; never attaches a debugger to the app)."""
    ln = conn.query("sysinfo", timeout=5)
    t = str(parse_kv(ln).get("title", "") if ln.startswith("SYSINFO") else "").upper()
    return None if (not t or set(t) == {"0"}) else t


def parse_kv(line: str) -> dict:
    out = {}
    for tok in line.split()[1:]:
        if "=" in tok:
            k, v = tok.split("=", 1)
            out[k] = int(v) if re.fullmatch(r"-?\d+", v) else v
    return out


# ---------------------------------------------------------------- screen

def grab_jpeg(conn: Conn) -> bytes:
    conn.send("pixelPeekBin")
    hdr = conn.line(timeout=10)          # the regular-screenshot fallback can take ~2 s; no guessing from a short timeout
    if hdr.startswith("JPG "):
        return conn.exact(int(hdr.split()[1]))
    raise SwkitError(f"pixelPeekBin: {hdr} (a library applet in front? try `swkit recover`)")


def grab_grid(conn: Conn):
    """(w, h, rgb) 160x90 block colours from the sysmodule's screenGrid."""
    conn.send("screenGrid")
    hdr = conn.line(timeout=10)
    if hdr.startswith("GRID "):
        _, w, h = hdr.split()
        w, h = int(w), int(h)
        return w, h, conn.exact(w * h * 3)
    raise SwkitError(f"screenGrid: {hdr} (a library applet in front? try `swkit recover`)")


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
    # Error applet ("The software was closed because an error occurred.", black in both themes): black background,
    # OK button with a cyan border; A dismisses it.
    def cyan(x, y):
        r, g, b = px(x, y)
        return g - r >= 60 and b - r >= 60 and g >= 100
    if (all(lum(x, y) < 20 for x, y in ((100, 100), (1180, 100), (100, 450), (1180, 450), (640, 600)))
            and cyan(460, 564) and cyan(820, 564) and lum(520, 564) < 20 and lum(760, 564) < 20):
        return dict(res, screen="error")
    top, mid = lum(640, 30), lum(640, 360)
    blue = sum(1 for x in (20, 300, 600, 900) if px(x, 712)[2] - px(x, 712)[0] > 50)
    if blue >= 3:
        if 100 <= top <= 175 and mid > 200:
            return dict(res, screen="dialog")
        # 0.8.6: hbmenu also has one uniform background above the app grid (right half, clear of the logo and the
        # selected app's text). A blue car bonnet under hood / driver cam filled the bottom row too (dev-2 2026-12-11,
        # 38/41 frames read hbmenu); its upper half is scenery.
        us, _ = spread(((880, 140), (1000, 200), (1120, 260), (880, 320), (1040, 360)))
        if us <= 8:
            return dict(res, screen="hbmenu")
        res["detail"] = "blue bottom row without hbmenu's uniform background"
    ps, pm = spread(((280, 240), (1000, 240), (640, 240), (280, 410), (1000, 410)))
    # Uniform centre panel over a dimmed screen (Sleep / power dialog, both themes). The panel must have edges: the dimmed
    # sides at y=240 differ from it, else a uniform game floor under a sky (Gridmap v2 HUD) passed as a dialog.
    if (ps <= 4 and abs(pm - top) >= 25
            and all(abs(lum(x, 240) - pm) >= 25 for x in (120, 1160))):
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
        d = json.loads(p.read_text(encoding="utf-8-sig"))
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


def ext_lease_files(cfg, args) -> list:
    """0.8.1: lease files of OTHER tools (a test runner's queue lock) that reboot-class actions must respect. Sources:
    --lease-file (repeatable), $SWKIT_LEASE_FILE (os.pathsep-separated), consoles.json "lease_file" (str or list).
    "{console}" in a path is replaced by the console name."""
    out = list(getattr(args, "lease_file", None) or [])
    out += [p for p in os.environ.get("SWKIT_LEASE_FILE", "").split(os.pathsep) if p.strip()]
    lf = cfg.get("lease_file")
    out += [lf] if isinstance(lf, str) else list(lf or [])
    return [p.replace("{console}", cfg.get("name", "")) for p in out]


def _ext_lease(path: str):
    """Read a JSON lease {"owner": ..., "expires": ...}. Returns None when the file is absent or expired; an unreadable
    file or expiry counts as active (refuse rather than reboot under someone)."""
    p = Path(path)
    if not p.exists():
        return None
    try:
        d = json.loads(p.read_text(encoding="utf-8-sig"))
        if not isinstance(d, dict):
            raise ValueError("not an object")
    except (OSError, ValueError) as e:
        return {"owner": "?", "file": str(p), "note": f"unreadable lease file ({e})"}
    d["file"] = str(p)
    exp = d.get("expires")
    if exp:
        try:
            s = str(exp).strip()
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            s = re.sub(r"(\.\d{6})\d+", r"\1", s)   # .NET writes 7 fractional digits
            t = datetime.fromisoformat(s)
            if t.tzinfo is None:
                t = t.astimezone()   # naive = local time
            if t <= datetime.now(timezone.utc):
                return None
        except ValueError:
            d["note"] = f"unparsable expires {exp!r}"
    return d


def check_ext_leases(cfg, args, action="reboot"):
    """0.8.1: refuse a reboot-class action while another tool's lease file names a different holder.
    --force-lease REASON overrides (reason required, echoed in the result)."""
    me = owner()
    for path in ext_lease_files(cfg, args):
        d = _ext_lease(path)
        if not d or d.get("owner") == me:
            continue
        why = (getattr(args, "force_lease", None) or "").strip()
        if why:
            log(f"--force-lease ({why}): {action} despite lease {d.get('owner')} in {d['file']}")
            return {"forced_lease": {"owner": d.get("owner"), "file": d["file"], "reason": why}}
        raise SwkitError(f"{action} refused: {d['file']} is held by {d.get('owner')} (tag {d.get('tag')}, until "
                         f"{d.get('expires')}){'; ' + d['note'] if d.get('note') else ''}. Wait for the holder, or pass "
                         f"--force-lease \"<reason>\" if you must", EXIT_BUSY, lease=d)
    return {}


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
    out = []
    with Conn(host, port, timeout=5, need=(0, 3)) as c:   # any nx-autodev build: also used right after install-sysmodule
        c.send(cmd)
        t_cmd = time.time()
        done = False
        while time.time() - t_cmd < 25 and not done:
            try:
                ln = c.line(timeout=max(0.1, 25 - (time.time() - t_cmd)))
            except SwkitError:
                break   # timeout, or the connection died (the console went down)
            if not ln.strip():
                continue
            out.append(ln)
            if (("GUARD:" in ln and "GUARD ok" not in ln) or "CHAIN:" in ln or "no reboot" in ln or "aborting" in ln
                    or "dry:" in ln or "rebooting" in ln):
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
                c.query("getVersion", timeout=3)
                silent = 0
            except SwkitError as e:
                if e.code != EXIT_TIMEOUT:
                    lost = True
                    break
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
    tb = time.time()
    while time.time() - tb < back_wait:
        try:
            with Conn(host, port, timeout=3, need=None) as c:
                cp = refresh_caps(c)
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
    """After a reboot: get to HOME. ZR only on 'start' frames, ZR x3 once on 'lock3', R+A on 'picker', HOME to wake 'dark'.
    Classifies from the screen grid every second; with frames_dir, a JPEG is kept whenever the screen class changes."""
    t0 = time.monotonic()
    st = {"screen": "none", "tile": None}
    start_seen = home_wrong = None
    n_a = n_home = n_picker = 0
    n_lock = 0
    last_a = last_home = last_lock = 0.0
    i = 0
    hist = []
    last_cls = None
    while time.monotonic() - t0 < timeout:
        el = time.monotonic() - t0
        try:
            with Conn(cfg["host"], cfg["port"], timeout=8, need=(0, 3)) as c:   # also right after a sysmodule update
                st = classify(*grab_grid(c))
                if frames_dir and st["screen"] != last_cls:
                    Path(frames_dir).mkdir(parents=True, exist_ok=True)
                    (Path(frames_dir) / f"frame-{i:03d}-{st['screen']}.jpg").write_bytes(grab_jpeg(c))
                    i += 1
                last_cls = st["screen"]
                hist.append([round(el, 1), st["screen"], st["tile"]])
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
                    press(c, "ZR", times=3, gap_ms=100)   # Screen Lock: the same button three times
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
                elif scr == "error":   # crash dialog left over from before the reboot (rare): A closes it
                    dismiss_error(c)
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
            if e.code == EXIT_REFUSED:
                raise
            hist.append([round(el, 1), "unreachable", str(e)[:60]])
        time.sleep(1)
    return False, dict(st, reason="timeout"), hist


# ---------------------------------------------------------------- commands

def cmd_info(cfg, args):
    with Conn(cfg["host"], cfg["port"], need=None) as c:
        cp = caps(c)
        out = {"ok": True, "kit": cp["kit"], "kit_version": cp["kit_version"], "uptime": cp["uptime"]}
        if not cp["kit"]:
            out.update(ok=False, error="not the nx-autodev sysmodule (stock sys-botbase or another build): copy the release "
                                      "zip's atmosphere/ folder to the SD card and reboot")
        else:
            si = parse_kv(c.query("sysinfo"))
            t = str(si.get("title", "")).upper()
            out.update(version=cp["version"], title_id=None if (not t or set(t) == {"0"}) else t, sysinfo=si,
                       supported=cp["ver"] >= MIN_KIT)
    lease = read_lease(cfg)
    out["lease"] = lease if lease and lease["active"] else None
    out["alert"] = alert_path(cfg).exists()
    want = getattr(args, "expect_kit", None)
    if want:   # 0.8.5: one-line per-arm version check (installed kit vs the version the arm expects)
        have = out.get("kit_version")
        out["expect_kit"] = want
        log(f"kit={have} expect={want} swkit={VERSION} {'OK' if have == want else 'MISMATCH'}")
        if have != want:
            raise SwkitError(f"kit version mismatch: console runs {have}, arm expects {want}", EXIT_REFUSED, **out)
    return out


def cmd_sysinfo(cfg, args):
    with Conn(cfg["host"], cfg["port"]) as c:
        ln = c.query("sysinfo", timeout=4)
    if not ln.startswith("SYSINFO"):
        raise SwkitError("sysinfo not supported by this sysmodule", reply=ln)
    out = {"ok": True, **parse_kv(ln)}
    if args.wake_rate:   # 0.6.6: the sysmodule's own thread wakes per second, measured with no connection in between
        if "wakes" not in out:
            raise SwkitError("this sysmodule has no wakes= counter (0.6.6+)", EXIT_REFUSED)
        time.sleep(args.wake_rate)
        with Conn(cfg["host"], cfg["port"]) as c:
            w2 = parse_kv(c.query("sysinfo", timeout=4))
        d = int(w2["wakes"]) - int(out["wakes"])
        out.update(wakes=int(w2["wakes"]), wakes_delta=d, wake_hz=round(d / args.wake_rate, 2),
                   wake_note="includes the ~3 wakes the second connection itself causes")
    return out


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


def png_read(data: bytes):
    """Minimal PNG decoder (8-bit gray / RGB / RGBA, not interlaced) -> (w, h, rgb bytes)."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise SwkitError("not a PNG", EXIT_USAGE)
    pos, idat, w = 8, [], 0
    while pos < len(data):
        n, t = struct.unpack(">I4s", data[pos:pos + 8])
        d = data[pos + 8:pos + 8 + n]
        pos += 12 + n
        if t == b"IHDR":
            w, h, bd, ct, _, _, il = struct.unpack(">IIBBBBB", d)
            if bd != 8 or ct not in (0, 2, 6) or il:
                raise SwkitError("PNG must be 8-bit gray/RGB/RGBA, not interlaced", EXIT_USAGE)
            bpp = {0: 1, 2: 3, 6: 4}[ct]
        elif t == b"IDAT":
            idat.append(d)
        elif t == b"IEND":
            break
    if not w:
        raise SwkitError("PNG without IHDR", EXIT_USAGE)
    raw, stride = zlib.decompress(b"".join(idat)), w * bpp
    prev, out = bytearray(stride), bytearray()
    for y in range(h):
        f, line = raw[y * (stride + 1)], bytearray(raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)])
        for i in range(stride):
            a = line[i - bpp] if i >= bpp else 0
            b, c = prev[i], prev[i - bpp] if i >= bpp else 0
            if f == 1:
                line[i] = (line[i] + a) & 255
            elif f == 2:
                line[i] = (line[i] + b) & 255
            elif f == 3:
                line[i] = (line[i] + (a + b) // 2) & 255
            elif f == 4:
                pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        prev = line
        if bpp == 3:
            out += line
        elif bpp == 4:
            out += b"".join(bytes(line[x * 4:x * 4 + 3]) for x in range(w))
        else:
            out += bytes(v for v in line for _ in range(3))
    return w, h, bytes(out)


def resample(w, h, rgb, tw, th):
    """Box-average (or nearest when upscaling) an RGB image to tw x th."""
    if (w, h) == (tw, th):
        return rgb
    out = bytearray()
    for y in range(th):
        y0, y1 = y * h // th, max(y * h // th + 1, (y + 1) * h // th)
        for x in range(tw):
            x0, x1 = x * w // tw, max(x * w // tw + 1, (x + 1) * w // tw)
            acc, n = [0, 0, 0], (y1 - y0) * (x1 - x0)
            for yy in range(y0, y1):
                row = yy * w * 3
                for xx in range(x0, x1):
                    i = row + xx * 3
                    acc[0] += rgb[i]
                    acc[1] += rgb[i + 1]
                    acc[2] += rgb[i + 2]
            out += bytes(v // n for v in acc)
    return bytes(out)


def image_diff(w, h, ref, cur, threshold=24, masks=()):
    """Compare two w x h RGB images. masks: (x0, y0, x1, y1) in 1280x720 screen pixels, ignored.
    Returns metrics + a per-pixel change map (0..255)."""
    sx, sy = 1280 / w, 720 / h
    skip = set()
    for x0, y0, x1, y1 in masks:
        for y in range(int(y0 // sy), min(h, int(-(-y1 // sy)))):
            for x in range(int(x0 // sx), min(w, int(-(-x1 // sx)))):
                skip.add(y * w + x)
    tot = changed = n = 0
    heat = bytearray(w * h)
    for i in range(w * h):
        if i in skip:
            continue
        d = max(abs(ref[i * 3 + k] - cur[i * 3 + k]) for k in range(3))
        tot += d
        n += 1
        heat[i] = d
        if d > threshold:
            changed += 1
    dd = bin(int(dhash(w, h, ref), 16) ^ int(dhash(w, h, cur), 16)).count("1")
    return {"mean_diff": round(tot / n, 2) if n else 0.0, "changed_pct": round(100.0 * changed / n, 2) if n else 0.0,
            "dhash_distance": dd, "compared_px": n, "threshold": threshold}, bytes(heat)


def cmd_diff(cfg, args):
    """Live screen vs a reference image (a `swkit grid ref.png` or `swkit shot` file); read-only."""
    rw, rh, ref = png_read(Path(args.reference).read_bytes()) if args.reference.lower().endswith(".png") else (0, 0, b"")
    if not rw:
        raise SwkitError("reference must be a PNG (swkit grid ref.png)", EXIT_USAGE)
    masks = []
    for m in args.mask or ():
        try:
            v = [float(x) for x in m.split(",")]
            assert len(v) == 4
        except (ValueError, AssertionError):
            raise SwkitError(f"--mask wants x0,y0,x1,y1 in 1280x720 pixels: {m}", EXIT_USAGE)
        masks.append(v)
    with Conn(cfg["host"], cfg["port"], timeout=20) as c:
        w, h, cur = grab_grid(c)
    ref = resample(rw, rh, ref, w, h)
    m, heat = image_diff(w, h, ref, cur, args.threshold, masks)
    res = dict({"ok": True, "w": w, "h": h, "reference": str(Path(args.reference).resolve())}, **m)
    res["match"] = m["changed_pct"] <= args.max_changed
    if args.save:
        Path(args.save).write_bytes(png_bytes(w, h, cur, 1))
        res["current"] = str(Path(args.save).resolve())
    if args.heatmap:   # changed pixels red over a dimmed current frame
        img = bytearray()
        for i in range(w * h):
            if heat[i] > args.threshold:
                img += bytes((255, min(255, 64 + heat[i]), 0)) if heat[i] < 128 else b"\xff\x00\x00"
            else:
                img += bytes(v // 3 for v in cur[i * 3:i * 3 + 3])
        Path(args.heatmap).write_bytes(png_bytes(w, h, bytes(img), 4))
        res["heatmap"] = str(Path(args.heatmap).resolve())
    if not res["match"] and args.fail:
        raise SwkitError(f"screen differs from reference: {m['changed_pct']} % changed", EXIT_ERR, **res)
    return res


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
    settle = getattr(args, "settle", 0) or 0
    with Conn(cfg["host"], cfg["port"], timeout=20) as c:
        t = time.perf_counter()
        w, h, rgb = grab_grid(c)
        st, hs = classify(w, h, rgb), dhash(w, h, rgb)
        reads, settled = 1, None
        if settle > 0:
            # 0.6.8: a transition frame (launch splash fading over hbmenu) can classify as `dialog`. Re-read until two
            # frames in a row agree on class + tile and look the same (dhash distance <= 6), for at most `settle` s.
            settled, end = False, time.monotonic() + settle
            while time.monotonic() < end:
                time.sleep(0.3)
                w, h, rgb = grab_grid(c)
                st2, hs2 = classify(w, h, rgb), dhash(w, h, rgb)
                reads += 1
                same = (st2["screen"], st2.get("tile")) == (st["screen"], st.get("tile")) and hamming(hs, hs2) <= 6
                st, hs = st2, hs2
                if same:
                    settled = True
                    break
        tid = title_id(c)
        st = merge_focus(st, focus_state(c), tid)   # 0.7.0: console state decides dialog when available
        ms = (time.perf_counter() - t) * 1000
    out = {"ok": True, **st, "title_id": tid, "hash": hs, "ms": round(ms, 1)}
    if settle > 0:
        out.update(settled=settled, reads=reads)
    if args.output:
        Path(args.output).write_bytes(png_bytes(w, h, rgb, 4))
        out["file"] = str(Path(args.output).resolve())
    return out


def cmd_focus(cfg, args):
    """0.7.0: what is in front, from console state. focus=app: no system screen covers the title (a dialog the title
    draws itself, e.g. hbmenu's NetLoader, still reads app). The hold-POWER overlay is invisible here."""
    with Conn(cfg["host"], cfg["port"], timeout=10) as c:
        f = focus_state(c)
    if f is None:
        raise SwkitError("focus needs nx-autodev 0.7.0 or newer on the console (swkit install-sysmodule ... --reboot)",
                         EXIT_REFUSED)
    return {"ok": True, **f}


def cmd_grcprobe(cfg, args):
    """0.8.2: read one grc:d stream for N s and count packets (no data kept). video pkts=0 -> no recording session for
    the running title; video >0 but audio 0 -> recording runs, its audio feed is empty."""
    with Conn(cfg["host"], cfg["port"], timeout=15, need=(0, 8, 3)) as c:
        beg = " begin=none" if getattr(args, "begin_none", False) else (" begin=skip" if args.no_begin else "")
        beg += " force" if getattr(args, "force", False) else ""
        ln = c.query(f"grcProbe {args.stream} {int(args.seconds)}" + beg,
                     timeout=int(args.seconds) + 15)
    if ln.startswith("ERR"):
        raise SwkitError(f"grcprobe: {ln[4:]}", EXIT_REFUSED)
    if not ln.startswith("GRCPROBE"):
        raise SwkitError(f"grcprobe: unexpected reply {ln[:120]!r}")
    kv = parse_kv(ln)
    pk = int(kv.get("pkts", 0))
    return {"ok": pk > 0, "stream": kv.get("stream"), "pkts": pk, "bytes": int(kv.get("bytes", 0)),
            "rc": kv.get("rc"), "stuck": int(kv.get("stuck", 0)), "begun": kv.get("begun"), "vc": int(kv.get("vc", -1)),
            "title": str(kv.get("title", "")).upper(),
            **({"abandoned": int(kv["abandoned"]), "gen": int(kv.get("gen", 0))} if "abandoned" in kv else {})}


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
    c = None
    while time.monotonic() - t0 < args.timeout:
        try:
            if c is None:   # one connection for the whole wait; reconnect after an error
                c = Conn(cfg["host"], cfg["port"], timeout=10)
            try:
                w, h, rgb = grab_grid(c)
            except SwkitError:
                c.close()
                c = None
                raise
            # wait stays image-only: callers wait for dialogs a title draws itself (hbmenu's NetLoader dialog runs under
            # the forwarder title id, focus=app), which console state would turn into `other` (0.7.0 OLED runner fail).
            st = classify(w, h, rgb)
            hsh = dhash(w, h, rgb)
            ok_polls += 1
            last = dict(st, hash=hsh)
            first = first or hsh
            matched = ("screen" if args.screen and st["screen"] == args.screen and (args.tile is None or st["tile"] == args.tile)
                       else "hash" if args.hash and hamming(hsh, args.hash) <= args.max_dist
                       else "change" if args.change and hamming(hsh, first) > args.max_dist else None)
            if matched:
                c.close()
                return {"ok": True, "matched": matched, **last, "s": round(time.monotonic() - t0, 1)}
        except SwkitError as e:
            if e.code == EXIT_REFUSED:
                raise
            errors += 1
            last_err = str(e)
        time.sleep(args.interval)
    if c is not None:
        c.close()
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
    return {"ok": True, "button": args.button.upper(), "note": "processed by the console; no HID acknowledgement, verify with a screenshot"}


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


def file_list(c, path="", force=False, missing_ok=False) -> list:
    """[(kind 'F'|'D', size|None, name)] of an SD folder. missing_ok: [] when it does not exist."""
    c.send((f"fileList {sd_path(path)}" + (" force" if force else "")) if path else "fileList")
    out = []
    while True:
        ln = c.line(timeout=30)
        if ln.startswith("ERR"):
            if missing_ok and "cannot open" in ln:
                return []
            raise SwkitError(ln)
        if ln.startswith("END"):
            return out
        kind, size, name = ln.split(" ", 2)
        # 0.6.3: names become PC paths in `get <folder>` / `crashes --fetch`: never trust a separator or a parent
        # reference from the other end (a spoofed host could otherwise write outside the target folder)
        if not name or name in (".", "..") or any(ch in name for ch in "/\\:") or any(ord(ch) < 32 for ch in name):
            raise SwkitError(f"fileList: refusing entry name {name!r}")
        out.append((kind, None if size == "-" else int(size), name))


def cmd_ls(cfg, args):
    with Conn(cfg["host"], cfg["port"]) as c:
        entries = [{"name": n, "dir": k == "D", "size": s} for k, s, n in file_list(c, args.path, args.force)]
    return {"ok": True, "path": args.path, "entries": entries}


def _get_header(c, path, force=False, off=None, maximum=None, total=False):
    """Send fileGet and read the header -> byte count (or (count, file size) with total=True)."""
    c.send(f"fileGet {sd_path(path)}" + (" force" if force else "") + (f" off={off}" if off is not None else "")
           + (f" max={maximum}" if maximum is not None else ""))
    hdr = c.line(timeout=15)
    if not hdr.startswith("FILE "):
        raise SwkitError(hdr or "fileGet: no reply")
    n = int(hdr.split()[1])
    return (n, int(parse_kv(hdr).get("size", n))) if total else n


def remote_get(c, path, force=False) -> bytes:
    """Small files (crash reports, logs) into memory."""
    n = _get_header(c, path, force)
    buf = bytearray()
    c.stream(n, buf.extend)
    return bytes(buf)


def remote_get_to(c, path, dest: Path, force=False) -> dict:
    """Stream a file of any size to dest (via dest.part, renamed when complete) with its SHA-256. Times out only when
    no data arrives for 30 s."""
    n = _get_header(c, path, force)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    h = hashlib.sha256()
    t = time.perf_counter()
    try:
        with open(part, "wb") as f:
            def sink(b):
                f.write(b)
                h.update(b)
            c.stream(n, sink)
        os.replace(part, dest)
    except BaseException:
        try:
            part.unlink()
        except OSError:
            pass
        raise
    s = time.perf_counter() - t
    return {"bytes": n, "sha256": h.hexdigest(), "s": round(s, 2), "mb_s": round(n / 1e6 / max(s, 1e-6), 2)}


def cmd_get(cfg, args):
    """A file, or a whole folder (recursive) when REMOTE is a folder: LOCAL is then the destination folder."""
    p = Path(args.local)
    with Conn(cfg["host"], cfg["port"], timeout=20) as c:
        tree = None
        try:
            if p.is_dir() or args.local.endswith(("/", "\\")):
                fp = p / Path(args.remote.rstrip("/")).name
            else:
                fp = p
            r = remote_get_to(c, args.remote, fp, args.force)
            return {"ok": True, "file": str(fp.resolve()), **r}
        except SwkitError as e:
            if "cannot open" not in str(e):
                raise
            try:
                file_list(c, args.remote, args.force)   # a folder (possibly empty)?
            except SwkitError:
                raise SwkitError(f"{args.remote}: no such file or folder on the SD card")
            tree = _remote_tree(c, args.remote.strip("/"), args.force)
            p.mkdir(parents=True, exist_ok=True)
        base = args.remote.strip("/")
        t, total, files = time.perf_counter(), 0, []
        for rel in sorted(tree):
            r = remote_get_to(c, f"{base}/{rel}", p / Path(*rel.split("/")), args.force)
            total += r["bytes"]
            files.append({"name": rel, "bytes": r["bytes"], "sha256": r["sha256"]})
        s = time.perf_counter() - t
    return {"ok": True, "folder": str(p.resolve()), "files": files, "bytes": total, "s": round(s, 2),
            "mb_s": round(total / 1e6 / max(s, 1e-6), 2)}


def cmd_tail(cfg, args):
    """Last lines of an SD text file; --follow prints new text as the file grows (one poll per --interval) until
    --duration / Ctrl+C, then one JSON summary line. A file that shrinks (rewritten) is read again from the start."""
    with Conn(cfg["host"], cfg["port"], timeout=15) as c:
        n, size = _get_header(c, args.remote, args.force, off=0, maximum=0, total=True)
        start = max(0, size - args.bytes)
        buf = bytearray()
        n, size = _get_header(c, args.remote, args.force, off=start, total=True)
        c.stream(n, buf.extend)
        text = bytes(buf).decode("utf-8", "replace")
        lines = text.splitlines()
        if start > 0 and lines:
            lines = lines[1:]   # first line is cut
        lines = lines[-args.lines:] if args.lines else lines
        pos = start + n
        if not args.follow:
            return {"ok": True, "remote": args.remote, "size": size, "lines": lines}
        out = open(args.out, "a", encoding="utf-8") if args.out else None
        for ln in lines:
            print(ln, flush=True)
            if out:
                out.write(ln + "\n")
        t0, got, resets = time.monotonic(), 0, 0
        try:
            while not args.duration or time.monotonic() - t0 < args.duration:
                time.sleep(args.interval)
                n, size = _get_header(c, args.remote, args.force, off=pos, maximum=4 << 20, total=True)
                if size < pos:   # truncated / rewritten
                    c.stream(n, lambda b: None)
                    pos, resets = 0, resets + 1
                    continue
                if n:
                    chunk = bytearray()
                    c.stream(n, chunk.extend)
                    pos += n
                    got += n
                    txt = bytes(chunk).decode("utf-8", "replace")
                    sys.stdout.write(txt)
                    sys.stdout.flush()
                    if out:
                        out.write(txt)
                        out.flush()
        except KeyboardInterrupt:
            pass
        finally:
            if out:
                out.close()
    print()
    return {"ok": True, "remote": args.remote, "size": size, "followed_bytes": got, "rewrites": resets,
            "s": round(time.monotonic() - t0, 1)}


_ESC = {ord(" "): "%20", ord("%"): "%25"}


def sd_path(p: str) -> str:
    """Validate an SD path and escape it for the line protocol (space -> %20, '%' -> %25; the sysmodule decodes)."""
    if not p or any(ord(ch) < 32 or ch in "\t\r\n" for ch in p) or ":" in p or "\\" in p or p.startswith("/") \
            or any(part in ("", ".", "..") for part in p.rstrip("/").split("/")):
        raise SwkitError(f"invalid SD path {p!r}: relative to sdmc:/, no '..', '.', empty parts, ':' or '\\\\'", EXIT_USAGE)
    return p.rstrip("/").translate(_ESC)


_PROTECTED = ("atmosphere/", "bootloader/", "nintendo/", "emummc/", "config/nx-autodev/")
_PROTECTED_FILES = ("payload.bin", "boot.dat", "boot.ini", "exosphere.ini", "hbmenu.nro")


def is_protected(path: str) -> bool:
    """Same write-protection rule as the sysmodule (it refuses those without force and closes the connection)."""
    p = path.lower().strip("/")
    return any(p == d[:-1] or p.startswith(d) for d in _PROTECTED) or p in _PROTECTED_FILES


def remote_put(c, src, remote: str, force=False) -> dict:
    """Upload bytes or a local file (streamed in 1 MiB chunks). Returns the device's timing fields."""
    if is_protected(remote) and not force:
        raise SwkitError(f"{remote} is write-protected on the console (system / boot / kit config files): add --force "
                         "only if you mean it", EXIT_REFUSED)
    size = len(src) if isinstance(src, (bytes, bytearray)) else Path(src).stat().st_size
    h = hashlib.sha256()
    c.send(f"filePut {sd_path(remote)} {size}" + (" force" if force else ""))
    try:
        if isinstance(src, (bytes, bytearray)):
            h.update(src)
            c.s.sendall(src)
        else:   # 0.6.3: exactly `size` bytes (a file growing during the upload sent extra bytes, read as commands)
            with open(src, "rb") as f:
                left = size
                while left:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        raise SwkitError(f"{src} shrank during the upload")
                    h.update(chunk)
                    c.s.sendall(chunk)
                    left -= len(chunk)
    except OSError as e:   # the console refused (bad path) and closed, or the link died: read its reason if it sent one
        try:
            ln = c.line(timeout=2)
        except SwkitError:
            ln = ""
        raise SwkitError(ln or f"upload of {remote} interrupted: {e}")
    ln = c.line(timeout=max(30, size / 1_000_000))   # the reply comes after the last byte is written to SD
    if not ln.startswith("OK"):
        raise SwkitError(ln or "filePut: no reply")
    kv = parse_kv(ln)
    if kv.get("sha256") and kv["sha256"] != h.hexdigest():   # 0.6.3: the console hashes what it received
        raise SwkitError(f"upload of {remote}: SHA-256 mismatch (console {kv['sha256']}, local {h.hexdigest()})")
    kv["sha256"] = h.hexdigest()
    kv["verified"] = "sha256" in ln
    return kv


def cmd_put(cfg, args):
    check_lease(cfg, args)
    size = Path(args.local).stat().st_size
    remote = args.remote.rstrip("/") + "/" + Path(args.local).name if args.remote.endswith("/") else args.remote
    t = time.perf_counter()
    with Conn(cfg["host"], cfg["port"], timeout=30) as c:
        dev = remote_put(c, args.local, remote, args.force)
    s = time.perf_counter() - t
    return {"ok": True, "remote": remote, "bytes": size, "s": round(s, 2), "mb_s": round(size / 1e6 / max(s, 1e-6), 2), "device": dev}


def _remote_hashes(c, paths, sizes) -> dict:
    """path -> sha256 hex (None if missing), batched so each command line stays well under the line limit. Replies are
    matched by position (the console prints paths decoded)."""
    out, batch, blen = {}, [], 0

    def flush():
        if not batch:
            return
        c.send("fileHash " + " ".join(sd_path(p) for p in batch))
        t = 10 + sum(sizes[p] for p in batch) / 10e6          # device hashes at > 20 MB/s
        for p in batch:
            h = c.line(timeout=t).split(" ", 2)[0]
            out[p] = None if h == "-" else h
        c.line(timeout=t)                                     # END
        batch.clear()

    for p in paths:
        if blen + len(p) > 12000:
            flush()
            blen = 0
        batch.append(p)
        blen += len(p) * 3 + 1
    flush()
    return out


def _remote_tree(c, base: str, force=False) -> dict:
    """rel path -> size for every file under SD folder base (recursive)."""
    out, todo = {}, [""]
    while todo:
        d = todo.pop()
        full = f"{base}/{d}".strip("/") if d else base
        for kind, size, name in file_list(c, full, force, missing_ok=True):
            rel = f"{d}/{name}" if d else name
            if kind == "D":
                todo.append(rel)
            else:
                out[rel] = size
    return out


def _manifest_path(cfg, base) -> Path:
    key = hashlib.sha256(f"{cfg['host']}:{cfg['port']}/{base}".encode()).hexdigest()[:16]
    return state_dir() / "sync" / f"{cfg['name']}-{key}.json"


def _local_sha(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def cmd_sync(cfg, args):
    """Upload the files of a local folder that differ on the SD folder (size, or SHA-256 when sizes match).
    A per-console manifest remembers what was uploaded / verified; unchanged local files (same size + mtime) of the same
    remote size skip hashing on the console unless --verify. --delete also removes remote files that are not local."""
    check_lease(cfg, args)
    root = Path(args.local)
    if not root.is_dir():
        raise SwkitError(f"not a folder: {root}", EXIT_USAGE)
    base = args.remote.strip("/")
    files = {}
    for p in sorted(root.rglob("*")):
        if p.is_file() and not p.is_symlink():
            rel = p.relative_to(root).as_posix()
            sd_path(f"{base}/{rel}" if base else rel)   # validates (raises on '..', ':', control characters)
            files[rel] = p
    mpath = _manifest_path(cfg, base)
    try:
        man = json.loads(mpath.read_text(encoding="utf-8")) if mpath.is_file() and not args.verify else {}
    except ValueError:
        man = {}
    full = (lambda rel: f"{base}/{rel}" if base else rel)
    t0 = time.perf_counter()
    up, same, sent, deleted, hashed, mode = [], 0, 0, [], 0.0, "size"
    lst = {rel: p.stat() for rel, p in files.items()}
    c = Conn(cfg["host"], cfg["port"], timeout=30)
    try:
        remote = _remote_tree(c, base)
        extra = sorted(set(remote) - set(files))
        if args.delete and not args.force:   # guard against a wrong local folder wiping an SD folder
            if base.count("/") < 1:
                raise SwkitError(f"--delete needs an app folder at least two levels deep (e.g. switch/myapp), not {base or 'the SD root'!r}", EXIT_REFUSED)
            if len(extra) > 20 and len(extra) > len(remote) // 2:
                raise SwkitError(f"--delete would remove {len(extra)} of {len(remote)} files in {base}: wrong local folder? "
                                 "(--dry lists them; --force skips this check)", EXIT_REFUSED)
        cand = [r for r in files if remote.get(r) == lst[r].st_size]
        need = [r for r in files if remote.get(r) != lst[r].st_size]
        trusted = [r for r in cand if man.get(r, [None, None])[:2] == [lst[r].st_size, lst[r].st_mtime_ns]]
        check = [r for r in cand if r not in trusted]
        same = len(trusted)
        if check and not args.size_only:
            mode = "sha256"
            th = time.perf_counter()
            import concurrent.futures
            with concurrent.futures.ThreadPoolExecutor(2) as ex:   # 0.6.3: local hashes while the console hashes
                local = {r: ex.submit(_local_sha, files[r]) for r in check}
                rh = _remote_hashes(c, [full(r) for r in check], {full(r): lst[r].st_size for r in check})
                hashed = time.perf_counter() - th
            for r in check:
                h = local[r].result()
                if rh.get(full(r)) == h:
                    same += 1
                    man[r] = [lst[r].st_size, lst[r].st_mtime_ns, h]
                else:
                    need.append(r)
        elif check:
            same += len(check)
        if not args.dry:
            for r in sorted(need):
                for attempt in (1, 2):   # one retry on a fresh connection (Wi-Fi stall / dropped link)
                    try:
                        dev = remote_put(c, files[r], full(r), args.force)
                        break
                    except SwkitError as e:
                        if attempt == 2 or e.code == EXIT_REFUSED or not ("closed" in str(e) or "lost" in str(e)
                                                                           or "timeout" in str(e) or "interrupted" in str(e)):
                            raise
                        log(f"upload of {r} failed ({e}); retrying once")
                        c.close()
                        c = Conn(cfg["host"], cfg["port"], timeout=30)
                up.append(r)
                sent += lst[r].st_size
                man[r] = [lst[r].st_size, lst[r].st_mtime_ns, dev["sha256"] if dev.get("verified") else None]
        if args.delete and not args.dry:
            for r in extra:
                ln = c.query(f"fileDel {sd_path(full(r))}" + (" force" if args.force else ""))
                if not ln.startswith("OK"):
                    raise SwkitError(f"delete {full(r)}: {ln}")
                deleted.append(r)
                man.pop(r, None)
    finally:
        c.close()
        if not args.dry:
            mpath.parent.mkdir(parents=True, exist_ok=True)
            mpath.write_text(json.dumps({r: v for r, v in man.items() if r in files}), encoding="utf-8")
    s = time.perf_counter() - t0
    out = {"ok": True, "remote": base, "files": len(files), "unchanged": same, "trusted_by_manifest": len(trusted),
           "compare": mode, "bytes": sent, "s": round(s, 2), "hash_s": round(hashed, 2),
           "mb_s": round(sent / 1e6 / max(s, 1e-6), 2) if sent else None}
    full_all = (lambda rels: [full(r) for r in rels])   # reported as full SD paths
    if args.dry:
        out["would_upload"] = full_all(sorted(need))
        out["would_delete" if args.delete else "remote_only"] = full_all(extra)
    else:
        out["uploaded"] = full_all(up)
        out["deleted" if args.delete else "remote_only"] = full_all(deleted if args.delete else extra)
    return out


def cmd_rm(cfg, args):
    check_lease(cfg, args)
    with Conn(cfg["host"], cfg["port"]) as c:
        ln = c.query(f"fileDel {sd_path(args.remote)}" + (" force" if args.force else ""))
    if not ln.startswith("OK"):
        raise SwkitError(ln)
    return {"ok": True, "removed": args.remote, "dir": ln == "OK dir"}


def cmd_crashes(cfg, args):
    d = "atmosphere/crash_reports"
    with Conn(cfg["host"], cfg["port"], timeout=20) as c:
        files = [{"name": n, "size": s} for k, s, n in file_list(c, d, missing_ok=True) if k == "F" and n.endswith(".log")]
        files.sort(key=lambda f: f["name"], reverse=True)   # names start with a timestamp
        files = files[:args.newest]
        if args.fetch:
            for f in files:
                dest = Path(args.fetch) / f["name"]
                remote_get_to(c, f"{d}/{f['name']}", dest)
                f["file"] = str(dest.resolve())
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


def boot_info_lines(c) -> list:
    c.send("bootInfo")
    lines = []
    while True:
        ln = c.line(timeout=10)
        lines.append(ln)
        if ln.startswith("END") or ln.startswith("ERR"):
            return lines


def cmd_setup(cfg, args):
    """First-run helper: read the console's boot setup, pick the reboot entry, optionally save it to consoles.json."""
    with Conn(cfg["host"], cfg["port"], timeout=10) as c:
        lines = boot_info_lines(c)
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
        cons = json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}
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
    forced = check_ext_leases(cfg, args, "reboot")
    prev = take_lease(cfg, "reboot", 20, getattr(args, "ignore_lease", False))
    try:
        with Conn(cfg["host"], cfg["port"], need=(0, 3)) as c:   # any nx-autodev build (e.g. right after install-sysmodule)
            tid = title_id(c)
        if tid and not args.allow_title and not args.dry:
            raise SwkitError(f"title {tid} is running; close it first or pass --allow-title", EXIT_REFUSED)
        code, lines = reboot_cmd(cfg, entry, lst, args.dry, args.no_unlock, kip, hw, args.payload,
                                 nandany=args.nand_any, chainok=args.chain_ok or bool(cfg.get("chainok")))
        out = {"ok": code == 0, "code": code, "lines": lines, "entry": entry, "list": lst, **forced}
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
                    st = classify(*grab_grid(c))   # same capture path as screenshots
                    return {"ok": True, "pressed": tried, **st}
                except SwkitError:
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
            b = b""
            while not b.endswith(b"\n") and len(b) < 8192:   # 0.6.5: the reply carries the state folder path
                d = s.recv(4096)
                if not d:
                    break
                b += d
            r = b.decode("utf-8", "replace").strip()
            return r if r.startswith("NXMUX") else None
    except OSError:
        return None


MUX_GRACE = 60   # an auto-started mux exits this long after its last stream / live registration


def mux_info(port=None):
    """Parsed NXMUX? reply ({"pid", "auto_stop", "idle_exit", "dir", "raw"}) or None. dir is None for an nxmux < 0.6.5."""
    r = mux_ping(port)
    if not r:
        return None
    head, _, d = r.partition(" dir=")
    info = parse_kv(head)
    info.update(raw=r, dir=d.strip() or None)
    return info


def _same_dir(a, b) -> bool:
    return os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(os.path.abspath(str(b)))


def _mux_ctl(line: str, port=None) -> str:
    with socket.create_connection(("127.0.0.1", port or mux_port()), timeout=2) as s:
        s.sendall(line.encode("ascii") + b"\n")
        s.settimeout(2)
        return s.recv(64).decode("ascii", "replace").strip()


def ensure_mux(auto=True, idle_exit=None):
    """Make sure the PC-wide stdio mux runs. Returns (True, info) or (False, reason).
    auto: started for a run / doctor / `mux register`: the mux exits by itself MUX_GRACE s after its last console stream
    and live registration (0.6.5). auto=False (`swkit mux start`): stay-up mode, exits after idle_exit s without a stream
    (default 3600, 0 = never); an already running auto-stop mux is switched to stay-up mode.
    A mux that reads another state folder is reported, never doubled (it would not see this swkit's registrations)."""
    port = mux_port()
    info = mux_info(port)
    if info:
        if info["dir"] and not _same_dir(info["dir"], mux_dir()):
            return False, (f"an nx-autodev mux already runs on TCP {port} with another state folder ({info['dir']}; "
                           f"this swkit uses {mux_dir()}): set SWITCH_KIT_STATE to match it, or stop that mux")
        if not auto:
            _mux_ctl(f"NXMUX STAY {3600 if idle_exit is None else idle_exit:g}", port)
            info = mux_info(port) or info
        return True, info["raw"]
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:   # same options as nxmux, so TIME_WAIT leftovers are not mistaken for another program
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(("0.0.0.0", port))
    except OSError:
        return False, f"TCP {port} is held by another program (an old-style `nxlink -s`, another listener?); app stdio will not be captured"
    finally:
        probe.close()
    cmd = [sys.executable, "-I", str(Path(__file__).resolve().with_name("nxmux.py")), "--dir", str(mux_dir()),
           "--port", str(port)]
    cmd += ["--auto-stop", str(MUX_GRACE)] if auto else ["--idle-exit", f"{3600 if idle_exit is None else idle_exit:g}"]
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


def mux_register(ip: str, log, ttl: float):
    """Route the console's next stdio stream to log, keeping an auto-stop mux alive for ttl s (lease first, then target,
    so a target never appears without its lease)."""
    d = mux_dir()
    (d / f"{ip}.lease").write_text(f"{time.time() + ttl:.1f}", encoding="utf-8")
    (d / f"{ip}.closed").unlink(missing_ok=True)
    (d / f"{ip}.target").write_text(str(log), encoding="utf-8")


def mux_unregister(ip: str, log=None) -> bool:
    """Remove the registration (only if it still points at log, when given: a later run may have re-registered)."""
    d = mux_dir()
    t = d / f"{ip}.target"
    try:
        if log is not None and t.read_text(encoding="utf-8-sig").strip() != str(log):
            return False
        t.unlink()
    except OSError:
        return False
    (d / f"{ip}.lease").unlink(missing_ok=True)
    return True


def mux_registrations() -> dict:
    d, now, out = mux_dir(), time.time(), {}
    for f in sorted(d.glob("*.target")):
        ip = f.name[:-len(".target")]
        r = {"log": f.read_text(encoding="utf-8-sig").strip(), "closed": (d / f"{ip}.closed").exists()}
        try:
            r["lease_s"] = round(float((d / f"{ip}.lease").read_text(encoding="utf-8-sig").strip()) - now)
        except (OSError, ValueError):
            r["lease_s"] = None   # legacy registration: live for 15 min after its last write
        out[ip] = r
    return out


def _mux_ip(args) -> str:
    if args.ip:
        return args.ip
    try:
        cfg = resolve_console(args)
    except SwkitError:
        cfg = {}
    if not cfg.get("host"):
        raise SwkitError("mux register / refresh / unregister need --console NAME, --host IP or --ip IP", EXIT_USAGE)
    return socket.gethostbyname(cfg["host"])


def cmd_mux(cfg, args):
    """status | start | stop | register | refresh | unregister. register/refresh/unregister are for launchers that upload
    with plain `nxlink -s` themselves (CI, other test runners): same files as `swkit run` writes (see tools/nxmux.py)."""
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
        ok, info = ensure_mux(auto=False, idle_exit=args.idle_exit)
        if not ok:
            raise SwkitError(info, EXIT_ERR)
    if args.action in ("register", "refresh", "unregister"):
        ip = _mux_ip(args)
        if args.action == "unregister":
            return {"ok": True, "ip": ip, "unregistered": mux_unregister(ip, args.log)}
        if args.action == "refresh":
            if not (mux_dir() / f"{ip}.target").exists():
                raise SwkitError(f"{ip} is not registered (mux register first)", EXIT_ERR)
            (mux_dir() / f"{ip}.lease").write_text(f"{time.time() + args.ttl:.1f}", encoding="utf-8")
            return {"ok": True, "ip": ip, "lease_s": args.ttl}
        if not args.log:
            raise SwkitError("mux register needs --log FILE (where this console's stdio goes)", EXIT_USAGE)
        ok, info = ensure_mux(auto=True)   # a mux on another state folder is reported, never doubled
        if not ok:
            raise SwkitError(info, EXIT_REFUSED if "state folder" in info else EXIT_ERR)
        log_path = Path(args.log).resolve()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        mux_register(ip, log_path, args.ttl)
        return {"ok": True, "ip": ip, "log": str(log_path), "lease_s": args.ttl, "mux": info,
                "note": "upload with `nxlink -a <console> -s app.nro` now; refresh before the lease ends if the gap is longer"}
    info = mux_info(port)
    return {"ok": True, "running": bool(info), "info": info["raw"] if info else None, "port": port, "dir": str(mux_dir()),
            "mux_dir": info.get("dir") if info else None, "auto_stop": float(info.get("auto_stop", 0)) if info else None,
            "registered": mux_registrations()}


def dismiss_error(c):
    """Press A on the error applet ('The software was closed because an error occurred.') and wait for it to go."""
    press(c, "A")
    st = None
    for _ in range(12):   # the fade to HOME passes through 'other' frames
        time.sleep(0.5)
        st = classify(*grab_grid(c))
        if st["screen"] not in ("error", "other", "dark"):
            return st
    if st["screen"] == "error":
        raise SwkitError("error dialog still up after A", EXIT_TIMEOUT)
    return st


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
    if st["screen"] == "error":   # left over from an earlier crash
        st = dismiss_error(c)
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
    try:
        launch_tile(c, tile)   # verified + timed on the console
    except SwkitError as e:
        if "no application started" not in str(e):   # e.g. the profile picker: handled below
            raise
    end = time.monotonic() + 30
    while time.monotonic() < end:
        st = classify(*grab_grid(c))
        if st["screen"] == "hbmenu":
            return st
        if st["screen"] == "picker":
            hold_click(c, "R", "A", 2000)
        time.sleep(0.1)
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
    rebooted = None
    try:
        if args.reboot_after:   # 0.5.0: R+A launches fail after ~80-180 per boot on HOS 22.x: reboot before that
            with Conn(cfg["host"], cfg["port"], timeout=20) as c:
                n = parse_kv(c.query("sysinfo", timeout=5)).get("launches")
            if isinstance(n, int) and n >= args.reboot_after:
                log(f"{n} launches since boot >= {args.reboot_after}: rebooting first")
                rargs = build_parser().parse_args(["--host", cfg["host"], "reboot"])
                rargs.lease_file, rargs.force_lease = getattr(args, "lease_file", None), getattr(args, "force_lease", None)
                rebooted = cmd_reboot(cfg, rargs)
                rebooted = {"launches": n, "home": rebooted.get("home"), "entry": rebooted.get("entry")}
        with Conn(cfg["host"], cfg["port"], timeout=20) as c:
            crash_before = set(list_crash_reports(c)) if not args.no_crash else set()
            ensure_hbmenu(cfg, args, c)
            press(c, "Y")
            end = time.monotonic() + 3
            while True:
                time.sleep(0.2)
                st = classify(*grab_grid(c))
                if st["screen"] == "dialog":
                    break
                if time.monotonic() > end:
                    raise SwkitError(f"NetLoader dialog not seen after Y (screen {st['screen']})", EXIT_REFUSED)
        logf = run_dir / "stdio.log"
        mode = args.stdio
        mux_note = None
        target = closed = None
        if mode == "mux":
            ok, info = ensure_mux()
            if ok:
                ip = socket.gethostbyname(cfg["host"])
                target, closed = mux_dir() / f"{ip}.target", mux_dir() / f"{ip}.closed"
                logf.write_bytes(b"")
                mux_register(ip, logf.resolve(), args.timeout + 120)   # lease: a crashed swkit can't hold the mux for ever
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
        ring = ClipRing(cfg, args.clip_fps, args.clip_seconds) if (args.clip_on_crash or args.clip_always) else None
        perf = PerfLog(cfg, run_dir / "perf.csv") if args.perf_every else None
        next_perf = t0
        with open(nxlog, "wb") as lf:
          p = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT)
          try:   # 0.6.3: nxlink never outlives swkit (Ctrl+C / an error used to leave it holding port 28771)
            next_shot = t0 + args.shot_every if args.shot_every else None
            while time.monotonic() - t0 < args.timeout:
                if perf and time.monotonic() >= next_perf:
                    next_perf += args.perf_every
                    try:
                        perf.sample()
                    except SwkitError as e:
                        log("telemetry off:", e)
                        perf.close()
                        perf = None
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
          finally:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(5)
                except subprocess.TimeoutExpired:
                    p.kill()
        if ring:   # the last frames include the moment the app ended
            ring.stop()
        if target is not None:
            mux_unregister(ip, logf.resolve())   # a later unregistered stream from this console must not land in this log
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
        if perf:
            perf.close()
            res["perf"] = perf.summary()
        if rebooted:
            res["rebooted_first"] = rebooted
        if not args.no_crash and not upload_failed:
            elf = Path(args.elf) if args.elf else nro.with_suffix(".elf")
            crash = None
            try:   # a clean exit lands on hbmenu / HOME at once: check the reports once without waiting
                with Conn(cfg["host"], cfg["port"], timeout=10) as c:
                    clean = classify(*grab_grid(c))["screen"] in ("hbmenu", "home")
            except SwkitError:
                clean = False
            for wait in ((0,) if clean else (1.5, 4)):   # after a crash, creport writes the report a moment later
                time.sleep(wait)
                try:
                    crash = collect_crash(cfg, crash_before, run_dir, elf)
                    if crash or timed_out:
                        break
                    with Conn(cfg["host"], cfg["port"], timeout=10) as c:   # wait longer only while an error dialog is up
                        if classify(*grab_grid(c))["screen"] not in ("dialog", "error"):
                            break
                except SwkitError as e:
                    log("crash check failed:", e)
                    break
            try:   # leave the console usable: close the error applet
                with Conn(cfg["host"], cfg["port"], timeout=10) as c:
                    if classify(*grab_grid(c))["screen"] == "error":
                        dismiss_error(c)
                        res["error_dialog"] = "dismissed"
            except SwkitError as e:
                res["error_dialog"] = f"not dismissed: {e}"
            if crash and ring:
                res["crash_clip"] = ring.save(run_dir / "crash_clip_frames", run_dir / "crash_clip.mp4")
            if crash:
                res["crash"] = crash
                raise SwkitError(f"the app crashed ({crash.get('exception') or crash.get('result')}); see crash.backtrace",
                                 EXIT_ERR, **res)
        if ring and args.clip_always and "crash_clip" not in res:
            res["clip"] = ring.save(run_dir / "clip_frames", run_dir / "clip.mp4")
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
    want = (getattr(args, "title", None) or "").upper()
    if want and args.tile is not None:
        raise SwkitError("give --tile or --title, not both", EXIT_USAGE)
    if want and not re.fullmatch(r"[0-9A-F]{16}", want):
        raise SwkitError("--title wants a 16-digit hex title id", EXIT_USAGE)
    tile = args.tile if args.tile is not None else cfg.get("tile", 0)
    with Conn(cfg["host"], cfg["port"], timeout=20) as c:
        extra = {}
        if want:
            require_kit(c, (0, 6, 8))
            tiles = app_tiles(c)
            if want not in tiles:
                raise SwkitError(f"title {want} is not installed (ns records: {len(tiles)})", EXIT_REFUSED, tiles=tiles)
            tile = tiles.index(want)
            if tile > 5:
                raise SwkitError(f"title {want} is HOME tile {tile}; only tiles 0-5 can be launched (start it once by hand "
                                 f"so it moves to the front)", EXIT_REFUSED)
            extra["moves"] = select_tile(c, tile)
        res = launch_tile(c, tile, override=not args.no_override)
    if want and res.get("title_id") and res["title_id"] != want:
        raise SwkitError(f"tile {tile} started {res['title_id']}, not {want} (HOME order differs from ns order)", EXIT_ERR,
                         **res)
    return dict({"ok": True, "tile": tile}, **extra, **res)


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
    remote = f"atmosphere/contents/{KIT_TID}/exefs.nsp"
    if args.reboot:
        check_ext_leases(cfg, args, "install-sysmodule --reboot")   # refuse before uploading, not halfway
    prev = take_lease(cfg, "install", 20, getattr(args, "ignore_lease", False))
    try:
        with Conn(cfg["host"], cfg["port"], timeout=30, need=(0, 3)) as c:   # any nx-autodev build can update itself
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
        def t(name, fn, n=args.reps):
            ms = []
            for _ in range(n):
                s = time.perf_counter()
                fn()
                ms.append((time.perf_counter() - s) * 1000)
            ms.sort()
            res[name] = {"median_ms": round(ms[len(ms) // 2], 1), "min_ms": round(ms[0], 1)}
        t("getVersion", lambda: c.query("getVersion"))

        def burst():   # 10 commands back to back, then the replies: per-command cost without the round trip
            for _ in range(10):
                c.send("getVersion")
            for _ in range(10):
                c.line()
        t("getVersion_x10_pipelined", burst)
        t("sysinfo", lambda: title_id(c))
        t("shot", lambda: grab_jpeg(c))
        t("grid", lambda: grab_grid(c))
        res["screenTiming"] = parse_kv(c.query("screenTiming"))
    return {"ok": True, "results": res}


# ---------------------------------------------------------------- crash reports + symbols

_CRASH_ADDR = re.compile(r"^\s*(PC|LR|ReturnAddress\[\d+\]):\s+([0-9a-fA-F]+)\s+\((.+?) \+ 0x([0-9a-fA-F]+)\)")


def list_crash_reports(c) -> list:
    """Names of the Atmosphere crash reports on the SD card (newest first; empty without the folder)."""
    return sorted((n for k, _s, n in file_list(c, "atmosphere/crash_reports", missing_ok=True)
                   if k == "F" and n.endswith(".log")), reverse=True)


def parse_crash(text: str) -> dict:
    """Atmosphere crash report -> result, process, exception and the PC / LR / return-address frames as module + offset."""
    out = {"frames": []}
    for ln in text.splitlines():
        s = ln.strip()
        for key, name in (("Result:", "result"), ("Process Name:", "process"), ("Program ID:", "program_id"), ("Type:", "exception")):
            if s.startswith(key) and name not in out:
                out[name] = s[len(key):].strip()
        m = _CRASH_ADDR.match(ln)
        if m:
            out["frames"].append({"kind": m.group(1), "addr": m.group(2).lower(), "module": m.group(3), "offset": int(m.group(4), 16)})
    seen, frames = set(), []
    for f in out["frames"]:   # the report lists the crashed thread first; keep the first copy of each frame
        k = (f["kind"], f["addr"])
        if k not in seen:
            seen.add(k)
            frames.append(f)
    out["frames"] = frames
    return out


def find_addr2line():
    if os.environ.get("ADDR2LINE"):
        return os.environ["ADDR2LINE"]
    for n in ("aarch64-none-elf-addr2line", "aarch64-none-elf-addr2line.exe"):
        for d in os.environ.get("PATH", "").split(os.pathsep):
            if d and Path(d, n).is_file():
                return str(Path(d, n))
        p = Path(os.environ.get("DEVKITPRO", "/opt/devkitpro")) / "devkitA64" / "bin" / n
        if p.is_file():
            return str(p)
    try:   # nxlink's devkitPro tree, if found
        root = Path(find_nxlink()[-1]).resolve().parents[2]
        for n in ("aarch64-none-elf-addr2line.exe", "aarch64-none-elf-addr2line"):
            if (root / "devkitA64" / "bin" / n).is_file():
                return str(root / "devkitA64" / "bin" / n)
    except (SwkitError, IndexError):
        pass
    return None


def symbolize(crash: dict, elf: Path, module: str = None) -> dict:
    """Resolve the frames of `module` (default: the module of PC) with addr2line on the app's .elf (NROs link at 0).
    Return addresses are looked up at offset-4 (the call instruction)."""
    frames = crash.get("frames", [])
    if not frames:
        return {"symbolized": False, "why": "no frames in the report"}
    module = module or next((f["module"] for f in frames if f["kind"] == "PC"), frames[0]["module"])
    tool = find_addr2line()
    if not tool:
        return {"symbolized": False, "why": "aarch64-none-elf-addr2line not found (devkitA64, or set ADDR2LINE)"}
    if not elf or not Path(elf).is_file():
        return {"symbolized": False, "why": f"no .elf ({elf}); pass --elf"}
    mine = [f for f in frames if f["module"] == module]
    offs = [f["offset"] - (0 if f["kind"] == "PC" else 4) for f in mine]
    pre = [sys.executable, tool] if tool.endswith(".py") else [tool]   # a .py stand-in is used by the offline tests
    p = subprocess.run(pre + ["-e", str(elf), "-f", "-C", "-a"] + [hex(o) for o in offs], capture_output=True, text=True, timeout=60)
    lines = p.stdout.splitlines()
    for k, f in enumerate(mine):   # -a -f: address line, function line, file:line per address
        f["function"] = lines[3 * k + 1] if 3 * k + 1 < len(lines) else "?"
        f["source"] = lines[3 * k + 2] if 3 * k + 2 < len(lines) else "?"
    return {"symbolized": True, "module": module, "elf": str(Path(elf).resolve()),
            "backtrace": [f"{f['kind']}: {f.get('function', '?')} ({f.get('source', '?')}) +0x{f['offset']:x}" for f in mine]}


def cmd_symbolize(cfg, args):
    text = Path(args.report).read_text(encoding="utf-8", errors="replace")
    crash = parse_crash(text)
    sym = symbolize(crash, Path(args.elf) if args.elf else None, args.module)
    return {"ok": sym.get("symbolized", False), **{k: crash.get(k) for k in ("result", "process", "program_id", "exception")}, **sym}


def collect_crash(cfg, before: set, run_dir: Path, elf) -> dict:
    """New crash reports since `before`: fetched into run_dir and symbolized. None when there is none."""
    with Conn(cfg["host"], cfg["port"], timeout=20) as c:
        new = [n for n in list_crash_reports(c) if n not in before]
        if not new:
            return None
        name = new[0]
        data = remote_get(c, f"atmosphere/crash_reports/{name}")
    f = run_dir / name
    f.write_bytes(data)
    crash = parse_crash(data.decode("utf-8", errors="replace"))
    out = {"report": str(f.resolve()), "count": len(new), **{k: crash.get(k) for k in ("result", "process", "program_id", "exception")}}
    out.update(symbolize(crash, elf))
    return out


# ---------------------------------------------------------------- 0.5.0: telemetry (perfStat: clocks / temps / battery; no capture)

PERF_COLS = ("t", "cpu_mhz", "gpu_mhz", "emc_mhz", "soc_c", "pcb_c", "batt_ma", "batt_avg_ma", "batt_mv", "battery", "charger",
             "perf", "title", "sample_us")


def perf_sample(c) -> dict:
    ln = c.query("perfStat", timeout=5)
    if not ln.startswith("PERF"):
        raise SwkitError(f"perfStat: {ln or 'no reply'}", EXIT_REFUSED)
    kv = parse_kv(ln)
    mc = lambda v: round(v / 1000, 1) if isinstance(v, int) and v > -100000 else None
    return {"cpu_mhz": kv.get("cpu_hz", 0) // 1000000, "gpu_mhz": kv.get("gpu_hz", 0) // 1000000, "emc_mhz": kv.get("emc_hz", 0) // 1000000,
            "soc_c": mc(kv.get("soc_mc")), "pcb_c": mc(kv.get("pcb_mc")), "batt_ma": kv.get("batt_ma"), "batt_avg_ma": kv.get("batt_avg_ma"),
            "batt_mv": kv.get("batt_mv"), "battery": kv.get("battery"), "charger": kv.get("charger"), "perf": kv.get("perf"),
            "title": str(kv.get("title", "")), "launches": kv.get("launches"), "sample_us": kv.get("us")}


class PerfLog:
    """Telemetry samples into a CSV plus a min/avg/max summary. One connection, reopened after an error."""

    def __init__(self, cfg, path: Path):
        self.cfg, self.path, self.rows, self.conn, self.t0 = cfg, path, [], None, time.monotonic()
        self.f = open(path, "w", encoding="utf-8", newline="")
        self.f.write(",".join(PERF_COLS) + "\n")

    def sample(self):
        try:
            if self.conn is None:
                self.conn = Conn(self.cfg["host"], self.cfg["port"], timeout=10)
            s = perf_sample(self.conn)
        except SwkitError as e:
            if self.conn:
                self.conn.close()
            self.conn = None
            if e.code == EXIT_REFUSED:
                raise
            return None
        s["t"] = round(time.monotonic() - self.t0, 2)
        self.rows.append(s)
        self.f.write(",".join("" if s.get(k) is None else str(s.get(k)) for k in PERF_COLS) + "\n")
        self.f.flush()
        return s

    def close(self):
        if self.conn:
            self.conn.close()
        self.f.close()

    def summary(self) -> dict:
        out = {"samples": len(self.rows), "csv": str(self.path.resolve())}
        for k in ("cpu_mhz", "gpu_mhz", "emc_mhz", "soc_c", "pcb_c", "batt_ma", "sample_us"):
            v = [r[k] for r in self.rows if isinstance(r.get(k), (int, float))]
            if v:
                out[k] = {"min": min(v), "avg": round(sum(v) / len(v), 1), "max": max(v)}
        return out


def cmd_perf(cfg, args):
    out = Path(args.out or (state_dir() / "perf" / f"perf-{cfg['name']}-{datetime.now():%Y%m%d-%H%M%S}.csv"))
    out.parent.mkdir(parents=True, exist_ok=True)
    pl = PerfLog(cfg, out)
    try:
        t_end = time.monotonic() + args.duration
        while True:
            t = time.monotonic()
            pl.sample()
            if t + args.every > t_end:
                break
            time.sleep(max(0.0, args.every - (time.monotonic() - t)))
    finally:
        pl.close()
    s = pl.summary()
    return {"ok": s["samples"] > 0, "every_s": args.every, **s, "last": pl.rows[-1] if pl.rows else None}


# ---------------------------------------------------------------- 0.6.0: console settings

HANDHELD_PLANS = {"1m": 0, "3m": 1, "5m": 2, "10m": 3, "30m": 4, "never": 5}
CONSOLE_PLANS = {"1h": 0, "2h": 1, "3h": 2, "6h": 3, "12h": 4, "never": 5}


def _plan(v, table) -> int:
    """Plan name -> value; a raw number 0-7 is passed through (restores values outside the known names, e.g. plan 6)."""
    if not v:
        return -1
    if v in table:
        return table[v]
    if v.isdigit() and int(v) <= 7:
        return int(v)
    raise SwkitError(f"unknown plan {v!r}: one of {', '.join(table)} or a raw value 0-7", EXIT_USAGE)


def _plan_name(table):
    inv = {v: k for k, v in table.items()}
    return lambda x: inv.get(int(x), f"raw {int(x)}") if str(x).lstrip("-").isdigit() and int(x) >= 0 else None


# free-count thresholds for a warning (memory is left out: the System pool is always ~99 % committed by design; threads
# run near 90 % normally on HOS 22.5)
RES_MIN_FREE = {"threads": 16, "events": 50, "sessions": 50, "tmem": 8}


def res_warnings(res) -> list:
    return [f"system {k}: {v['cur']}/{v['limit']} ({v['limit'] - v['cur']} free)" for k, v in res["system"].items()
            if k in RES_MIN_FREE and v["limit"] > 0 and v["limit"] - v["cur"] < RES_MIN_FREE[k]]


def read_resources(c) -> dict:
    """resStat -> {"system": {res: {"cur", "limit", "pct"}}, "applet": {res: cur}, "launches": n}."""
    ln = c.query("resStat", timeout=5)
    if not ln.startswith("RES"):
        raise SwkitError(ln)
    out = {"system": {}, "applet": {}}
    for kv in ln.split()[1:]:
        k, v = kv.split("=", 1)
        if k.startswith("sys_"):
            cur, lim = (int(x) for x in v.split("/"))
            out["system"][k[4:]] = {"cur": cur, "limit": lim, "pct": round(100 * cur / lim, 1) if lim > 0 else None}
        elif k.startswith("applet_"):
            out["applet"][k[7:]] = int(v)
        elif k == "launches":
            out["launches"] = int(v)
    return out


def cmd_resources(cfg, args):
    """Kernel resources in use (System group: am, qlaunch, sysmodules; plus the applet pool). Run it before / after
    launches: a value that grows with every launch is a leak (the R+A launch failures after ~80-180 launches)."""
    with Conn(cfg["host"], cfg["port"]) as c:
        r = read_resources(c)
    return {"ok": True, **r, "warnings": res_warnings(r)}


LED_STATES = ("auto", "off", "on", "slow", "fast", "triple", "game", "attention")


def cmd_led(cfg, args):
    """HOME-button LED as a status light (sysmodule 0.6.8+): auto = status light (fast = transfer, slow = PC commands,
    game = app running); attention = operator must act on the console (pin it, then led auto); triple = identify. Needs a right Joy-Con or Pro Controller; no input is sent, so no lease is needed."""
    with Conn(cfg["host"], cfg["port"], need=None) as c:
        require_kit(c, (0, 6, 9) if args.state in ("auto", "game", "attention") else (0, 6, 8))
        r = c.query(f"led {args.state}", timeout=5)
    if not r.startswith("OK"):
        raise SwkitError(f"led: {r}")
    kv = parse_kv(r)
    return {"ok": True, "state": args.state, "pads": kv.get("pads"), "set": kv.get("set"),
            **({"warning": "no controller with a HOME LED attached"} if not kv.get("set") else {})}


def cmd_settings(cfg, args):
    """Show the settings that matter for unattended use; --auto-sleep / --docked-sleep change Auto-Sleep (a console
    setting: agents ask the user first). Prints the old values so they can be restored."""
    with Conn(cfg["host"], cfg["port"]) as c:
        if args.auto_sleep or args.docked_sleep:
            check_lease(cfg, args)
            h = _plan(args.auto_sleep, HANDHELD_PLANS)
            k = _plan(args.docked_sleep, CONSOLE_PLANS)
            ln = c.query(f"setSleep {h} {k}", timeout=5)
            if not ln.startswith("OK"):
                raise SwkitError(ln)
            old = {kk: v.split("->") for kk, v in (x.split("=") for x in ln.split()[1:])}
            nh, nc = _plan_name(HANDHELD_PLANS), _plan_name(CONSOLE_PLANS)
            return {"ok": True, "auto_sleep": {"old": nh(old["sleep_handheld"][0]), "new": nh(old["sleep_handheld"][1])},
                    "docked_sleep": {"old": nc(old["sleep_console"][0]), "new": nc(old["sleep_console"][1])}}
        k = parse_kv(c.query("sysCheck", timeout=5))
    return {"ok": True, "auto_sleep": _plan_name(HANDHELD_PLANS)(k.get("sleep_handheld")),
            "docked_sleep": _plan_name(CONSOLE_PLANS)(k.get("sleep_console")),
            "screen_lock": k.get("screen_lock") == 1, "theme": {0: "white", 1: "black"}.get(k.get("theme"), k.get("theme"))}


# ---------------------------------------------------------------- 0.6.0: repro clips

def find_ffmpeg():
    """ffmpeg from $FFMPEG or PATH; None when missing (clip then keeps the frames only)."""
    if os.environ.get("FFMPEG") and Path(os.environ["FFMPEG"]).is_file():
        return os.environ["FFMPEG"]
    for n in ("ffmpeg", "ffmpeg.exe"):
        for d in os.environ.get("PATH", "").split(os.pathsep):
            if d and Path(d, n).is_file():
                return str(Path(d, n))
    return None


def record_frames(c, seconds, fps, folder: Path) -> list:
    """Screenshots as fast as the link allows (two requests in flight), or at most fps per second.
    Returns [(t_seconds, file)] with the PC arrival time of each frame."""
    folder.mkdir(parents=True, exist_ok=True)
    frames, inflight, t0 = [], 0, time.monotonic()
    gap = 1.0 / fps if fps else 0.0
    next_req = t0
    while True:
        now = time.monotonic()
        recording = now - t0 < seconds
        while recording and inflight < 2 and now >= next_req:
            c.send("pixelPeekBin")
            inflight += 1
            next_req = max(next_req + gap, now) if gap else now
        if not inflight:
            if not recording:
                break
            time.sleep(max(0.0, next_req - now))
            continue
        hdr = c.line(timeout=10)
        if not hdr.startswith("JPG "):
            raise SwkitError(f"pixelPeekBin: {hdr}")
        data = c.exact(int(hdr.split()[1]))
        inflight -= 1
        f = folder / f"frame_{len(frames):05d}.jpg"
        f.write_bytes(data)
        frames.append((time.monotonic() - t0, f))
    return frames


def _ffq(p: Path) -> str:
    """Quote a path for an ffmpeg concat list (a ' in the path broke the list)."""
    return "'" + p.resolve().as_posix().replace("'", "'\\''") + "'"


def encode_clip(frames, out: Path, ffmpeg, fps_out=30, subs: Path = None) -> dict:
    """Frames with their real timestamps -> constant-rate H.264 MP4 (concat demuxer with per-frame durations)."""
    lst = out.with_suffix(".txt")
    with open(lst, "w", encoding="utf-8") as h:
        for i, (t, f) in enumerate(frames):
            nxt = frames[i + 1][0] if i + 1 < len(frames) else t + (t - frames[i - 1][0] if i else 0.05)
            h.write(f"file {_ffq(f)}\nduration {max(nxt - t, 0.001):.4f}\n")
        h.write(f"file {_ffq(frames[-1][1])}\n")
    cmd = [ffmpeg, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst)]
    if subs:   # soft subtitle track (telemetry), no font or burn-in needed
        cmd += ["-i", str(subs), "-map", "0:v", "-map", "1:s", "-c:s", "mov_text", "-metadata:s:s:0", "title=telemetry"]
    cmd += ["-vf", f"fps={fps_out}", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "23", str(out)]
    p = subprocess.run(cmd, capture_output=True, text=True)
    lst.unlink(missing_ok=True)
    if p.returncode:
        raise SwkitError(f"ffmpeg failed: {p.stderr.strip()[-300:]}")
    return {"video": str(out.resolve()), "bytes": out.stat().st_size}


class ClipRing:
    """0.6.2: keeps the last `seconds` of screen at `fps` in memory while an app runs (own connection, one capture per
    frame, nothing pipelined). Opt-in: each capture costs the running app a little (README "Recording cost")."""

    def __init__(self, cfg, fps, seconds):
        import collections
        import threading
        self.cfg, self.gap = cfg, 1.0 / fps
        self.frames = collections.deque(maxlen=max(2, int(round(fps * seconds))))
        self.stop_ev = threading.Event()
        self.errors = 0
        self.t0 = time.monotonic()
        self.th = threading.Thread(target=self._loop, daemon=True)
        self.th.start()

    def _loop(self):
        c = None
        nxt = time.monotonic()
        while not self.stop_ev.is_set():
            try:
                if c is None:
                    c = Conn(self.cfg["host"], self.cfg["port"], timeout=10)
                jpg = grab_jpeg(c)
                self.frames.append((time.monotonic() - self.t0, jpg))
            except SwkitError:
                self.errors += 1
                if c:
                    c.close()
                c = None
                self.stop_ev.wait(1.0)
            nxt += self.gap
            self.stop_ev.wait(max(0.0, nxt - time.monotonic()))
            nxt = max(nxt, time.monotonic() - self.gap)
        if c:
            c.close()

    def stop(self):
        self.stop_ev.set()
        self.th.join(15)

    def save(self, folder: Path, video: Path) -> dict:
        """Write the buffered frames (and an MP4 when ffmpeg is there)."""
        folder.mkdir(parents=True, exist_ok=True)
        frames = []
        for i, (t, jpg) in enumerate(list(self.frames)):
            f = folder / f"frame_{i:05d}.jpg"
            f.write_bytes(jpg)
            frames.append((t, f))
        out = {"frames": len(frames), "frames_dir": str(folder.resolve()), "capture_errors": self.errors}
        if len(frames) >= 2:
            out["covers_s"] = round(frames[-1][0] - frames[0][0], 1)
            ff = find_ffmpeg()
            if ff:
                try:
                    out.update(encode_clip(frames, video, ff))
                except SwkitError as e:
                    out["video_error"] = str(e)
        return out


def _srt_time(t):
    ms = int(round(max(t, 0) * 1000))
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


def perf_srt(rows, every, offset, path: Path):
    """Telemetry samples -> SRT, one cue per sample, times relative to the first video frame."""
    with open(path, "w", encoding="utf-8", newline="\n") as h:
        for i, r in enumerate(rows):
            a = r["t"] - offset
            b = (rows[i + 1]["t"] if i + 1 < len(rows) else r["t"] + every) - offset
            if b <= 0:
                continue
            parts = []
            if r.get("cpu_mhz") is not None:
                parts.append(f"CPU {r['cpu_mhz']} GPU {r.get('gpu_mhz')} EMC {r.get('emc_mhz')} MHz")
            if r.get("soc_c") is not None:
                parts.append(f"SoC {r['soc_c']} C PCB {r.get('pcb_c')} C")
            if r.get("batt_ma") is not None:
                parts.append(f"{r['batt_ma']} mA")
            h.write(f"{i + 1}\n{_srt_time(a)} --> {_srt_time(b)}\n{' | '.join(parts) or 'no data'}\n\n")


def cmd_clip(cfg, args):
    """Record the screen for --seconds into an MP4 (needs ffmpeg) plus the JPEG frames. Read-only: no lease needed.
    --perf S adds telemetry every S s on a second connection: <out>.perf.csv + a soft subtitle track in the MP4."""
    import threading
    out = Path(args.output)
    folder = Path(args.frames) if args.frames else out.with_name(out.stem + "_frames")
    perf, stop, th = None, threading.Event(), None
    if args.perf:
        perf = PerfLog(cfg, out.with_name(out.stem + ".perf.csv"))

        def loop():
            while not stop.is_set():
                try:
                    perf.sample()
                except SwkitError:
                    pass
                stop.wait(args.perf)
        th = threading.Thread(target=loop, daemon=True)
        th.start()
    au, au_th = None, None
    if getattr(args, "audio", False):   # 0.8.0: grc:d audio on its own connection (the kit streams it off its main loop)
        au = {"t": None, "res": None, "err": None, "wav": out.with_suffix(".wav")}

        def au_loop():
            try:
                au["res"] = audio_stream(cfg, args.seconds + 1, au["wav"], core=args.audio_core,
                                         on_start=lambda t: au.__setitem__("t", t))
            except SwkitError as e:
                au["err"] = e
        au_th = threading.Thread(target=au_loop, daemon=True)
        au_th.start()
        t_wait = time.monotonic()
        while au["t"] is None and au["err"] is None and time.monotonic() - t_wait < 12:
            time.sleep(0.01)
        if au["err"] is not None:
            if perf:
                stop.set()
                th.join(15)
                perf.close()
            raise au["err"]
    try:
        with Conn(cfg["host"], cfg["port"], timeout=15) as c:
            t_clip = time.monotonic()
            frames = record_frames(c, args.seconds, args.fps, folder)
    finally:
        if perf:
            stop.set()
            th.join(15)
            perf.close()
        if au_th:
            au_th.join(args.seconds + 30)
    if not frames:
        raise SwkitError("no frames captured")
    subs = None
    if perf:   # frame times count from t_clip, perf times from perf.t0
        off = (t_clip - perf.t0) + frames[0][0]
        subs = out.with_name(out.stem + ".perf.srt")
        perf_srt(perf.rows, args.perf, off, subs)
    span = frames[-1][0] - frames[0][0]
    res = {"ok": True, "frames": len(frames), "frames_dir": str(folder.resolve()), "s": round(frames[-1][0], 2),
           "fps": round((len(frames) - 1) / span, 1) if span > 0 else None}
    ff = None if args.frames_only else find_ffmpeg()
    if perf:
        res["perf"] = perf.summary()
        res["perf"]["srt"] = str(subs.resolve())
    if ff:
        res.update(encode_clip(frames, out, ff, subs=subs if perf and perf.rows else None))
        if au and au["res"] and au["t"] is not None:   # audio start relative to the first video frame (+-1 frame, unmeasured)
            res.update(mux_audio(out, au["wav"], au["t"] - (t_clip + frames[0][0]), ff))
        if not args.keep_frames and not args.frames:
            shutil.rmtree(folder, ignore_errors=True)
            res.pop("frames_dir")
    elif not args.frames_only:
        res["note"] = "ffmpeg not found ($FFMPEG or PATH): kept the JPEG frames only"
    if au:
        if au["err"] is not None:
            res["audio_error"] = str(au["err"])
        elif au["res"]:
            res["audio"] = au["res"]
            if au["res"].get("ok") is False:   # 0.8.5: digital silence: the clip is fine, its audio track is not
                res["audio_error"] = au["res"].get("error")
    return res


# ---------------------------------------------------------------- 0.8.0: audio (grc:d)

AUDIO_BPS = 48000 * 4   # PCM s16 stereo 48 kHz


def wav_header(nbytes: int) -> bytes:
    return (b"RIFF" + struct.pack("<I", 36 + nbytes) + b"WAVEfmt " +
            struct.pack("<IHHIIHH", 16, 1, 2, 48000, AUDIO_BPS, 4, 16) + b"data" + struct.pack("<I", nbytes))


class AudioLevels:
    """0.8.5: level summary of s16 stereo 48 kHz PCM as it streams: peak dBFS, share of non-zero samples, first
    non-zero second, and seconds that are exactly zero (digital silence)."""

    def __init__(self):
        import array
        self._arr, self.n, self.nz, self.peak, self.first, self._sec_nz, self.zero_s, self._tail = array.array, 0, 0, 0, None, 0, 0, b""

    def feed(self, b):
        b = self._tail + bytes(b)
        k = len(b) & ~1
        self._tail = b[k:]
        a = self._arr("h", b[:k])
        for x in a:   # per sample: fine at 192 kB/s
            if x:
                self.nz += 1
                self._sec_nz += 1
                ax = -x if x < 0 else x
                if ax > self.peak:
                    self.peak = ax
                if self.first is None:
                    self.first = self.n / 96000
            self.n += 1
            if self.n % 96000 == 0:
                if not self._sec_nz:
                    self.zero_s += 1
                self._sec_nz = 0

    def result(self):
        import math
        return {"peak_dbfs": round(20 * math.log10(self.peak / 32768), 1) if self.peak else None,
                "nonzero_pct": round(100 * self.nz / self.n, 1) if self.n else 0.0,
                "first_sound_s": round(self.first, 2) if self.first is not None else None, "zero_s": self.zero_s}


def audio_stream(cfg, seconds, out: Path, core=2, prio=44, force=False, on_start=None, no_begin=False, preroll=0.0,
                 raw=False) -> dict:
    """Record the running title's final audio mix (grc:d game-recording feed) into a WAV. on_start(t) gets the PC
    monotonic time the stream header arrived (~ the first sample, for muxing). Needs nx-autodev 0.8.0 and a title whose
    NACP allows video capture."""
    out = Path(out)
    # 0.8.7 pre-roll: grc:d sometimes starts silent (OLED 0.8.6: first sound at 4.77 s, 0.8.5: 0 s); record the extra
    # seconds first and keep them out of the WAV (their level summary is reported as preroll_first_sound_s).
    # 0.8.8: preroll="auto" (S = max wait, default 20): drop leading zero samples until the first sound, then keep
    # `seconds`; the rest of the stream is read and discarded (END stats still arrive). OLED 0.8.7: silence lasted
    # 11.6 s after Begin, longer than the fixed 6 s pre-roll.
    import math
    auto = isinstance(preroll, str)
    if auto:
        pre = math.ceil(float(preroll[5:] or 20)) if preroll.startswith("auto:") else 20
    else:
        pre = max(0, math.ceil(preroll)) if preroll else 0
    skip = 0 if auto else pre * AUDIO_BPS
    keep_max = int(seconds * 48000) * 4
    with Conn(cfg["host"], cfg["port"], timeout=15, need=(0, 8, 4)) as c:   # 0.8.0 no Begin; 0.8.0-0.8.2 wrong NACP byte; 0.8.0-0.8.3 only one stream per boot (fd 1 reuse)
        c.send(f"audioStream {int(seconds) + pre} core={int(core)} prio={int(prio)}" + (" force" if force else "")
               + (" begin=skip" if no_begin else ""))
        ln = c.line(timeout=12)   # setup: NACP check + up to 2 x 3 s waiting for grc:d
        if ln.startswith("ERR"):
            raise SwkitError(f"audio: {ln[4:]}", EXIT_REFUSED)
        if not ln.startswith("AUDIO "):
            raise SwkitError(f"audio: unexpected reply {ln[:80]!r}")
        t_start = time.monotonic()
        hdr = parse_kv(ln)
        if on_start:
            on_start(t_start)
        total = 0
        lv, lv0 = AudioLevels(), AudioLevels()
        left = [skip]
        st = {"on": not auto, "kept": 0, "pre": 0}

        def sink(b):
            if left[0]:
                k = min(left[0], len(b))
                lv0.feed(b[:k])
                left[0] -= k
                b = b[k:]
            if not st["on"]:
                i = next((j for j in range(0, len(b) - 3, 4) if b[j:j + 4] != b"\0\0\0\0"), None)
                if i is None:
                    st["pre"] += len(b)
                    return
                st["pre"] += i
                st["on"] = True
                b = b[i:]
            if b and st["kept"] < keep_max:
                b = b[:keep_max - st["kept"]]
                st["kept"] += len(b)
                f.write(b)
                lv.feed(b)
        # 0.8.9: PC receive gaps (> 100 ms between chunk headers) and raw mode: the receiver only writes the stream to
        # <out>.raw; pre-roll / levels / WAV are computed from the file afterwards (rules out the PC side).
        rgaps, t_last = [], time.monotonic()
        rawp = out.with_suffix(".raw")
        with open(out, "wb") as f:
            f.write(wav_header(0))
            rf = open(rawp, "wb") if raw else None
            try:
                while True:
                    n = struct.unpack("<I", c.exact(4, timeout=15))[0]
                    now = time.monotonic()
                    if now - t_last > 0.1:
                        rgaps.append([round(t_last - t_start, 3), round(1000 * (now - t_last))])
                    t_last = now
                    if n == 0:
                        break
                    if n > 0x20000:
                        raise SwkitError(f"audio: bad chunk length {n}")
                    c.stream(n, rf.write if raw else sink, idle=15)
            finally:
                if rf:
                    rf.close()
            if raw:
                with open(rawp, "rb") as rf:
                    while True:
                        b = rf.read(1 << 16)
                        if not b:
                            break
                        sink(b)
            total = st["kept"]
            f.seek(0)
            f.write(wav_header(total))
        end = parse_kv(c.line(timeout=5))
        tl, kgaps = [], []
        if end.get("tl") is not None:   # 0.8.9: timeline + gap lines until AUDIO DONE
            while True:
                ln = c.line(timeout=5)
                if ln.startswith("AUDIO DONE"):
                    break
                if ln.startswith("AUDIO TL "):
                    tl += [[int(x) for x in e.split(",")] for e in ln[9:].strip().split(";") if e]
                elif ln.startswith("AUDIO GAPS "):
                    kgaps += [[int(x) for x in e.split(":")] for e in ln[11:].strip().split(",") if e]
    res = {"ok": True, "audio": str(out.resolve()), "bytes": total, "s": round(total / AUDIO_BPS, 3),
           "begun": hdr.get("begun"), "core": hdr.get("core"), "pkts": end.get("pkts"), "drops": end.get("drops", 0),
           "stuck": end.get("stuck", 0), **lv.result()}
    if end.get("abandoned") is not None:   # 0.8.10: pending grc:d Transfers abandoned (session closed) by this stream; gen = this boot
        res["abandoned"] = end.get("abandoned"); res["grcd_gen"] = end.get("gen")
    pk = res["pkts"] or 0
    res["drop_pct"] = round(100 * (res["drops"] or 0) / pk, 1) if pk else 0.0   # each drop = one ~21 ms grc:d packet spliced out
    if hdr.get("sndbuf") is not None:
        res["sndbuf"] = hdr.get("sndbuf")
    if end.get("ring_hi") is not None:
        res["ring_hi"] = end.get("ring_hi")
    res["t_local"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    res["recv_gaps"] = rgaps   # [t_s after the header, ms without a chunk]
    if raw:
        res["raw"] = str(rawp.resolve())
    for k in ("send_max_ms", "send_slow", "send_ms", "full_ms"):
        if end.get(k) is not None:
            res[k] = end.get(k)
    if end.get("tl") is not None:
        # gaps: [t_s in the WAV, dropped s]; kit offsets count kept stream bytes, the WAV starts after the pre-roll
        cut = skip if not auto else st["pre"]
        res["gaps"] = [[round((o - cut) / AUDIO_BPS, 3), round(n / AUDIO_BPS, 3)] for o, n in kgaps
                       if 0 <= o - cut <= total]
        res["gaps_before_wav"] = sum(1 for o, _ in kgaps if o - cut < 0)
        bars = [e[4] for e in tl if e[4] >= 0]
        res["wifi_bars_min"] = min(bars) if bars else None
        meta = {"t_local": res["t_local"], "gaps": res["gaps"], "recv_gaps": rgaps,
                "timeline_cols": ["s", "drops", "ring_kb", "send_max_ms", "wifi_bars"], "timeline": tl}
        mp = out.with_suffix(".meta.json")
        mp.write_text(json.dumps(meta), encoding="utf-8")
        res["meta"] = str(mp.resolve())
    if auto:
        res["preroll_s"] = round(st["pre"] / AUDIO_BPS, 2)   # leading silence dropped
        res["preroll_max_s"] = pre
    elif pre:
        res["preroll_s"] = pre
        res["preroll_first_sound_s"] = lv0.result()["first_sound_s"]
    if (total or auto) and res["first_sound_s"] is None:
        # 0.8.5: grc:d can deliver all-zero PCM with rc 0 / drops 0 while the title plays sound (OLED 2026-12-16,
        # cause open). Never report that as a good recording.
        res.update(ok=False, error="digital silence: grc:d delivered only zero samples (title muted, or the recording "
                                   "feed is not carrying the title's audio)")
    short = seconds - total / AUDIO_BPS
    if res["drops"] or short > 0.1:
        res["warning"] = (f"{res['drops']} packets dropped" if res["drops"] else "") + \
                         (f"{' / ' if res['drops'] else ''}{short:.2f} s short (title exited or grc:d stopped?)" if short > 0.1 else "")
    return res


def mux_audio(video: Path, wav: Path, offset: float, ffmpeg) -> dict:
    """Add the WAV as an AAC track to the MP4 in place. offset = audio start minus video start (s)."""
    tmp = video.with_name(video.stem + ".mux.mp4")
    a_in = ["-itsoffset", f"{offset:.3f}", "-i", str(wav)] if offset >= 0 else ["-ss", f"{-offset:.3f}", "-i", str(wav)]
    cmd = [ffmpeg, "-y", "-loglevel", "error", "-i", str(video)] + a_in + \
          ["-map", "0", "-map", "1:a", "-c", "copy", "-c:a", "aac", "-b:a", "192k", str(tmp)]
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode:
        tmp.unlink(missing_ok=True)
        raise SwkitError(f"ffmpeg audio mux failed: {p.stderr.strip()[-300:]}")
    os.replace(tmp, video)
    return {"video": str(video.resolve()), "bytes": video.stat().st_size, "av_offset_s": round(offset, 3)}


def cmd_audio(cfg, args):
    """0.8.0: record what the console plays (the running title's final mix) into a WAV, PCM s16 stereo 48 kHz.
    Read-only for the console's UI; the first use after a boot starts grc:d's game-recording feed (until the reboot)."""
    return audio_stream(cfg, args.seconds, Path(args.output), core=args.core, prio=args.prio, force=args.force,
                        no_begin=args.no_begin,
                        preroll=args.preroll if str(args.preroll).startswith("auto") else float(args.preroll),
                        raw=args.raw)


# ---------------------------------------------------------------- 0.5.0: wake, doctor

def cmd_wake(cfg, args):
    """Wake a dark console with HOME (it often needs 2-4 presses), optionally unlock Start / Screen Lock to HOME."""
    check_alert(cfg, args)
    check_lease(cfg, args)
    hist = []
    with Conn(cfg["host"], cfg["port"], timeout=20) as c:
        st = classify(*grab_grid(c))
        hist.append(st["screen"])
        if st["screen"] == "error":   # crash dialog: A closes it (HOME would just leave it waiting)
            st = dismiss_error(c)
            hist.append(st["screen"])
        tries = 0
        while st["screen"] == "dark" and tries < args.tries:
            press(c, "HOME")
            tries += 1
            time.sleep(3.5)
            st = classify(*grab_grid(c))
            hist.append(st["screen"])
        if args.unlock:
            for _ in range(4):
                if st["screen"] == "start":
                    press(c, "ZR")
                elif st["screen"] == "lock3":
                    press(c, "ZR", times=3, gap_ms=100)
                else:
                    break
                time.sleep(1.2)
                st = classify(*grab_grid(c))
                hist.append(st["screen"])
    awake = st["screen"] != "dark"
    if not awake:
        raise SwkitError(f"still dark after {tries} HOME presses (asleep without Wi-Fi, or display off)", EXIT_TIMEOUT, history=hist)
    return {"ok": True, "home_presses": tries, "history": hist, **st}


def local_ip_for(host) -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((socket.gethostbyname(host), 9))   # no packet is sent; picks the interface that routes to the console
        return s.getsockname()[0]
    finally:
        s.close()


def cmd_doctor(cfg, args):
    """One report of everything that breaks unattended use: console settings, sysmodule, reboot setup, PC tools, firewall."""
    checks = []

    def add(name, status, detail, fix=None):
        checks.append({"check": name, "status": status, "detail": detail, **({"fix": fix} if fix else {})})

    try:
        c = Conn(cfg["host"], cfg["port"], timeout=10, need=None)
    except SwkitError as e:
        add("reachable", "fail", str(e), "console asleep / off / other network; Auto-Sleep Never, fixed IP")
        return {"ok": False, "checks": checks}
    with c:
        cp = caps(c)
        add("reachable", "ok", f"{cfg['host']}:{cfg['port']}")
        if not cp["kit"]:
            add("sysmodule", "fail", "not the nx-autodev sysmodule (stock sys-botbase or another build)",
                "copy the release zip's atmosphere/ folder to the SD card and reboot")
            return {"ok": False, "checks": checks}
        if cp["ver"] < MIN_KIT:
            add("sysmodule", "fail", f"nx-autodev {cp['kit_version']} is older than {'.'.join(map(str, MIN_KIT))}",
                "swkit install-sysmodule <exefs.nsp from the release> --reboot")
            return {"ok": False, "checks": checks}
        add("sysmodule", "ok", f"nx-autodev {cp['kit_version']}")
        add("access token", "ok" if cp.get("auth") else "info", "set" if cp.get("auth") else "none (open to the LAN)",
            None if cp.get("auth") else "optional: config/nx-autodev/token (README Security)")
        si = parse_kv(c.query("sysinfo", timeout=5))
        add("firmware", "ok", f"HOS {si.get('fw')} / AMS {si.get('ams')} / {si.get('hw')}")
        if si.get("charger") in (0, "0"):
            add("power", "warn", f"battery {si.get('battery')} %, not charging", "connect the charger for long sessions")
        else:
            add("power", "ok", f"battery {si.get('battery')} %, charger {si.get('charger')}")
        k = parse_kv(c.query("sysCheck", timeout=5))
        hs, cs = k.get("sleep_handheld"), k.get("sleep_console")
        add("auto-sleep (handheld)", "ok" if hs == 5 else "fail", "Never" if hs == 5 else f"plan {hs} (sleep drops Wi-Fi)",
            None if hs == 5 else "System Settings > Sleep Mode > Auto-Sleep (handheld): Never")
        add("auto-sleep (docked)", "ok" if isinstance(cs, int) and cs >= 5 else "warn", "Never" if cs == 5 else f"plan {cs}",
            None if isinstance(cs, int) and cs >= 5 else "System Settings > Sleep Mode > Auto-Sleep (TV): Never")
        add("screen lock", "info", "on (handled: unlock presses ZR x3)" if k.get("screen_lock") == 1 else "off")
        add("theme", "info", {0: "Basic White", 1: "Basic Black"}.get(k.get("theme"), f"id {k.get('theme')}"))
        free = k.get("sd_free", -1)
        if isinstance(free, int) and free >= 0:
            gb = free / 1e9
            add("sd free", "ok" if gb >= 2 else "warn", f"{gb:.1f} GB free of {k.get('sd_total', 0) / 1e9:.0f} GB",
                None if gb >= 2 else "free some space on the SD card")
        n = k.get("launches", 0)
        add("launches since boot", "ok" if n < args.launch_warn else "warn", str(n),
            None if n < args.launch_warn else "R+A launches start failing after ~80-180 on HOS 22.x: swkit reboot (or run --reboot-after N)")
        try:
            res = read_resources(c)
            w = res_warnings(res)
            ss = res["system"].get("sessions", {})
            add("kernel resources", "warn" if w else "ok", "; ".join(w) or f"system sessions {ss.get('cur')}/{ss.get('limit')}",
                "close to a system limit (a leak?): swkit reboot" if w else None)
        except SwkitError as e:
            add("kernel resources", "warn", str(e))
        lines = boot_info_lines(c)
        plan = plan_reboot(parse_boot_info(lines), cfg.get("reboot_entry"), cfg.get("reboot_list", 0) or 0, cfg.get("kipmatch", ""))
        if plan["question"] or not plan["chain_ok"]:
            add("remote reboot", "warn", plan["question"] or "; ".join(plan["warnings"]), "swkit setup (README First-time setup)")
        else:
            add("remote reboot", "ok", f"entry {plan['recommended']['entry']} ({plan['recommended'].get('why', 'configured')})")
        tid = title_id(c)
    add("alert file", "fail" if alert_path(cfg).exists() else "ok", "present: a recovery failed earlier" if alert_path(cfg).exists() else "none",
        "look at the frames it names, then swkit alert --clear" if alert_path(cfg).exists() else None)
    lease = read_lease(cfg)
    add("lease", "info", f"held by {lease.get('owner')} until {lease.get('expires')}" if lease and lease.get("active") else "free")
    add("running title", "info", tid or "none")
    try:
        nx = find_nxlink()
        add("nxlink", "ok", " ".join(nx))
    except SwkitError as e:
        add("nxlink", "warn", str(e), "install devkitPro switch-tools (needed by swkit run)")
    if args.no_net:
        add("app output path", "info", "skipped (--no-net)")
    else:
        ok, info = ensure_mux()
        if not ok:
            add("app output path", "fail", info, "stop the other program on TCP 28771 (an old nxlink -s?)")
        else:
            pc = local_ip_for(cfg["host"])
            ip = socket.gethostbyname(cfg["host"])
            logf = state_dir() / "nxmux" / f"doctor-{ip}.log"
            logf.write_bytes(b"")
            mux_register(ip, logf.resolve(), 120)
            word = f"d{int(time.time())}"
            r, got = "", False
            try:
                with Conn(cfg["host"], cfg["port"], timeout=10) as c:
                    r = c.query(f"netTest {pc} {mux_port()} {word}", timeout=8)
                got = False
                for _ in range(20):
                    if word in logf.read_text(encoding="utf-8", errors="replace"):
                        got = True
                        break
                    time.sleep(0.2)
            finally:
                mux_unregister(ip, logf.resolve())
            if got:
                add("app output path", "ok", f"console -> {pc}:{mux_port()} reaches the PC (nxlink stdio will arrive)")
            elif r.startswith("OK"):
                add("app output path", "fail", f"console connected to {pc}:{mux_port()} but nothing arrived", "check mux.log in the state folder")
            else:
                add("app output path", "fail", f"console cannot reach {pc}:{mux_port()}: {r}",
                    "allow Python inbound TCP 28771 on private networks in the PC firewall")
    bad = [x for x in checks if x["status"] == "fail"]
    return {"ok": not bad, "fail": len(bad), "warn": sum(1 for x in checks if x["status"] == "warn"), "checks": checks}


# ---------------------------------------------------------------- 0.5.0: input macros

_NPAD_BITS = [("A", 0), ("B", 1), ("X", 2), ("Y", 3), ("LSTICK", 4), ("RSTICK", 5), ("L", 6), ("R", 7), ("ZL", 8), ("ZR", 9),
              ("PLUS", 10), ("MINUS", 11), ("DLEFT", 12), ("DUP", 13), ("DRIGHT", 14), ("DDOWN", 15)]


def macro_play(cfg, path: Path, speed=1.0, dry=False) -> dict:
    """Run a macro file. Lines (one per step, '#' comments):
       press B [hold_ms] | down B | up B | stick LEFT|RIGHT x y [ms] | touch x y | wait seconds | shot file.jpg | screen CLASS [timeout]
    Timing is scheduled against one clock (no drift); network jitter is typically a few ms."""
    steps = []
    for no, raw in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        ln = raw.split("#", 1)[0].strip()
        if not ln:
            continue
        p = ln.split()
        op = p[0].lower()
        try:
            if op in ("press", "down", "up"):
                if p[1].upper() not in BUTTONS:
                    raise ValueError(f"unknown button {p[1]}")
                steps.append((op, p[1].upper(), int(p[2]) if len(p) > 2 else 0))
            elif op == "stick":
                steps.append((op, p[1].upper(), int(p[2]), int(p[3]), int(p[4]) if len(p) > 4 else -1))
            elif op == "touch":
                steps.append((op, int(p[1]), int(p[2])))
            elif op == "wait":
                steps.append((op, float(p[1])))
            elif op == "shot":
                steps.append((op, p[1]))
            elif op == "screen":
                steps.append((op, p[1].lower(), float(p[2]) if len(p) > 2 else 10.0))
            else:
                raise ValueError(f"unknown step {op}")
        except (IndexError, ValueError) as e:
            raise SwkitError(f"{path}:{no}: {e}: {raw.strip()}", EXIT_USAGE)
    if dry:
        return {"steps": len(steps), "played": 0}
    held, done, t0 = set(), 0, time.perf_counter()
    due = 0.0
    with Conn(cfg["host"], cfg["port"], timeout=20) as c:
        try:
            for st in steps:
                op = st[0]
                if op == "wait":
                    due += st[1] / speed
                    d = t0 + due - time.perf_counter()
                    if d > 0:
                        time.sleep(d)
                elif op == "press":
                    if st[2]:
                        c.send(f"press {st[1]}")
                        time.sleep(st[2] / 1000 / speed)
                        c.send(f"release {st[1]}")
                        due += st[2] / 1000 / speed
                    else:
                        c.send(f"click {st[1]}")
                elif op == "down":
                    c.send(f"press {st[1]}")
                    held.add(st[1])
                elif op == "up":
                    c.send(f"release {st[1]}")
                    held.discard(st[1])
                elif op == "stick":
                    c.send(f"setStick {st[1]} {st[2]} {st[3]}")
                    if st[4] >= 0:
                        time.sleep(st[4] / 1000 / speed)
                        c.send(f"setStick {st[1]} 0 0")
                        due += st[4] / 1000 / speed
                elif op == "touch":
                    c.send(f"touch {st[1]} {st[2]}")
                elif op == "shot":
                    Path(st[1]).parent.mkdir(parents=True, exist_ok=True)
                    Path(st[1]).write_bytes(grab_jpeg(c))
                elif op == "screen":
                    t_end = time.monotonic() + st[2]
                    while classify(*grab_grid(c))["screen"] != st[1]:
                        if time.monotonic() > t_end:
                            raise SwkitError(f"macro: screen {st[1]} not reached within {st[2]} s (step {done + 1})", EXIT_TIMEOUT, played=done)
                        time.sleep(0.3)
                    due = time.perf_counter() - t0
                done += 1
        finally:
            for b in held:   # never leave a button held
                c.send(f"release {b}")
            c.send("setStick LEFT 0 0")
            c.send("setStick RIGHT 0 0")
    return {"steps": len(steps), "played": done, "s": round(time.perf_counter() - t0, 2)}


def macro_record(cfg, path: Path, duration: float, hz: float = 30.0, deadzone: int = 3000) -> dict:
    """Record the console's physical controller (handheld / players 1-8) into a macro file by polling inputState."""
    lines = [f"# recorded {datetime.now().isoformat(timespec='seconds')} from {cfg['name']} at {hz:g} Hz"]
    prev_b, prev_l, prev_r = 0, (0, 0), (0, 0)
    t_last = t0 = time.perf_counter()
    n = 0
    q = lambda v: 0 if abs(v) < deadzone else int(round(v / 1024.0) * 1024) if abs(v) < 32000 else (32767 if v > 0 else -32767)
    with Conn(cfg["host"], cfg["port"], timeout=10) as c:
        while time.perf_counter() - t0 < duration:
            t = time.perf_counter()
            ln = c.query("inputState", timeout=5)
            if not ln.startswith("INPUT"):
                raise SwkitError(f"inputState: {ln}", EXIT_REFUSED)
            kv = parse_kv(ln)
            b = int(str(kv.get("buttons", "0x0")), 16)
            seen = int(str(kv.get("seen", "0x0")), 16)   # 0.5.0 sysmodule: buttons in hid's sample ring since the last poll
            ls, rs = (q(kv.get("lx", 0)), q(kv.get("ly", 0))), (q(kv.get("rx", 0)), q(kv.get("ry", 0)))
            ev = []
            for name, bit in _NPAD_BITS:
                if (b ^ prev_b) >> bit & 1:
                    ev.append(f"{'down' if b >> bit & 1 else 'up'} {name}")
                elif (seen & ~b & ~prev_b) >> bit & 1:   # pressed and released between two polls
                    ev.append(f"press {name} 50")
            if ls != prev_l:
                ev.append(f"stick LEFT {ls[0]} {ls[1]}")
            if rs != prev_r:
                ev.append(f"stick RIGHT {rs[0]} {rs[1]}")
            if ev:
                lines.append(f"wait {t - t_last:.3f}")
                lines.extend(ev)
                t_last = t
                n += len(ev)
            prev_b, prev_l, prev_r = b, ls, rs
            time.sleep(max(0.0, 1.0 / hz - (time.perf_counter() - t)))
    for name, bit in _NPAD_BITS:   # close anything still held
        if prev_b >> bit & 1:
            lines.append(f"up {name}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"file": str(path.resolve()), "events": n, "s": round(time.perf_counter() - t0, 1)}


def cmd_macro(cfg, args):
    check_alert(cfg, args)
    if args.action == "record":
        return {"ok": True, **macro_record(cfg, Path(args.file), args.duration, args.hz)}
    check_lease(cfg, args)
    return {"ok": True, **macro_play(cfg, Path(args.file), args.speed, args.dry)}


# ---------------------------------------------------------------- 0.6.7: step files (`swkit do`) and --brief

DO_READ_ONLY = {"info", "sysinfo", "shot", "grid", "pixel", "screen", "hash", "focus", "grcprobe", "audio", "wait", "ls", "get", "tail", "crashes", "perf",
                "resources", "diff", "clip", "symbolize", "bench", "alert", "doctor"}
DO_REFUSED = {"do": "no nested step files", "lease": "`do` takes and releases the lease itself",
              "setup": "run setup by hand", "install-sysmodule": "run install-sysmodule by hand"}
DO_FILE_KEYS = ("file", "folder", "video", "frames_dir", "log", "csv", "heatmap", "current", "nxlink_log", "srt")
_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _do_tokens(line):
    """Split like a shell, but keep backslashes (Windows paths): quotes group, nothing escapes."""
    lex = shlex.shlex(line, posix=True)
    lex.whitespace_split, lex.escape, lex.commenters = True, "", ""
    return list(lex)


def _do_field(res, path):
    cur = res
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and re.fullmatch(r"-?\d+", part) and -len(cur) <= int(part) < len(cur):
            cur = cur[int(part)]
        else:
            raise KeyError(path)
    return cur


def _do_str(v):
    return "true" if v is True else "false" if v is False else "null" if v is None else str(v)


def _do_compare(have, op, want):
    if op == "~":
        return re.search(want, _do_str(have)) is not None
    hs = _do_str(have)
    if op in ("=", "!="):
        return (hs == want) == (op == "=")
    try:
        a, b = float(hs), float(want)
    except ValueError:
        return False
    return {"<": a < b, ">": a > b, "<=": a <= b, ">=": a >= b}[op]


def _do_files(res, acc):
    if isinstance(res, dict):
        for k, v in res.items():
            if k in DO_FILE_KEYS and isinstance(v, str) and v not in acc:
                acc.append(v)
            elif isinstance(v, dict):
                _do_files(v, acc)


def do_parse(path: Path):
    """Step file -> [(line_no, op, tokens)]. op: cmd | set | sleep | retry | try | expect | save | keep | on-fail."""
    steps = []
    for no, raw in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        ln = raw.strip()
        if not ln or ln.startswith("#"):
            continue
        try:
            t = _do_tokens(ln)
        except ValueError as e:
            raise SwkitError(f"{path.name}:{no}: {e}: {ln}", EXIT_USAGE)
        op = t[0].lower()
        if op in ("set", "sleep", "retry", "try", "expect", "save", "keep", "on-fail"):
            need = {"set": 2, "sleep": 2, "retry": 3, "try": 2, "expect": 2, "save": 2, "keep": 2, "on-fail": 2}[op]
            if len(t) < need:
                raise SwkitError(f"{path.name}:{no}: '{op}' needs more arguments: {ln}", EXIT_USAGE)
            if op == "retry" and not re.fullmatch(r"\d+", t[1]):
                raise SwkitError(f"{path.name}:{no}: retry N COMMAND (N = extra attempts): {ln}", EXIT_USAGE)
            steps.append((no, op, t[1:]))
        else:
            steps.append((no, "cmd", t))
    return steps


def _do_cmd_tokens(op, t):
    """The swkit command inside a step, or None (set / sleep / expect / save / keep)."""
    if op == "cmd":
        return t
    if op in ("try", "on-fail"):
        return t
    if op == "retry":
        return t[1:]
    return None


def cmd_do(cfg, args):
    """Run a step file: one swkit command per line plus set / sleep / retry / try / expect / save / keep / on-fail.
    The lease is taken once (only when a step sends input), every step runs in this process, and one short JSON
    result comes back: ok, the failed step, kept values and the files the steps wrote."""
    path = Path(args.file)
    if not path.is_file():
        raise SwkitError(f"no step file {path}", EXIT_USAGE)
    steps = do_parse(path)
    t_start = datetime.now()
    v = {"console": cfg["name"], "host": cfg["host"], "recipe_dir": str(path.resolve().parent),
         "ts": t_start.strftime("%Y%m%d-%H%M%S")}
    out_dir = Path(args.out) if args.out else state_dir() / "do" / f"{path.stem}_{v['ts']}"
    v["out"] = str(out_dir)
    for kv in args.var or []:
        if "=" not in kv:
            raise SwkitError(f"--var needs NAME=VALUE: {kv}", EXIT_USAGE)
        k, val = kv.split("=", 1)
        v[k.strip()] = val
    cli_vars = set(v)
    ap = build_parser()

    def subst(tok, no, values, loose=False):
        def rep(m):
            if m.group(1) in values:
                return str(values[m.group(1)])
            if loose:
                return "1"
            raise SwkitError(f"{path.name}:{no}: unknown variable ${{{m.group(1)}}}", EXIT_USAGE)
        return _VAR.sub(rep, tok)

    def parse_cmd(toks, no):
        if toks[0].startswith("-"):
            raise SwkitError(f"{path.name}:{no}: global options (--console, --host, ...) belong on the `do` command line", EXIT_USAGE)
        if toks[0] in DO_REFUSED:
            raise SwkitError(f"{path.name}:{no}: '{toks[0]}' not allowed in a step file: {DO_REFUSED[toks[0]]}", EXIT_USAGE)
        if toks[0] == "tail" and any(x in ("-f", "--follow") for x in toks):
            raise SwkitError(f"{path.name}:{no}: tail --follow streams forever; use tail -n N", EXIT_USAGE)
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                a = ap.parse_args(toks)
        except SystemExit:
            msg = (err.getvalue().strip().splitlines() or ["bad arguments"])[-1]
            raise SwkitError(f"{path.name}:{no}: {msg}: {' '.join(toks)}", EXIT_USAGE)
        for k in ("console", "host", "port", "token", "ignore_lease", "ignore_alert"):
            setattr(a, k, getattr(args, k, None))
        return a

    # check every step before touching the console (unknown commands, bad options, refused commands)
    static = dict(v)
    needs_lease = False
    for no, op, t in steps:
        if op == "set":
            if "=" not in t[0]:
                raise SwkitError(f"{path.name}:{no}: set NAME=VALUE", EXIT_USAGE)
            k, val = t[0].split("=", 1)
            if k not in cli_vars:   # --var wins over set
                static[k] = subst(val, no, static, loose=True)
        elif op == "save":
            for x in t:
                static[x.split("=", 1)[0]] = "1"
        elif op == "sleep":
            try:
                float(subst(t[0], no, static, loose=True))
            except ValueError:
                raise SwkitError(f"{path.name}:{no}: sleep SECONDS", EXIT_USAGE)
        elif op == "expect":
            for x in t:
                if not re.match(r"^[\w.-]+(<=|>=|!=|=|<|>|~)", x):
                    raise SwkitError(f"{path.name}:{no}: expect FIELD=VALUE (also != < > <= >= ~): {x}", EXIT_USAGE)
        ct = _do_cmd_tokens(op, t)
        if ct:
            a = parse_cmd([subst(x, no, static, loose=True) for x in ct], no)
            if a.cmd not in DO_READ_ONLY and op != "on-fail":
                needs_lease = True
    n_actions = sum(1 for s in steps if s[1] != "on-fail")
    if args.dry:
        return {"ok": True, "recipe": str(path), "steps": n_actions, "sends_input": needs_lease, "out": v["out"]}

    if needs_lease:
        check_alert(cfg, args)
        check_lease(cfg, args)
    prev = take_lease(cfg, tag=f"do:{path.stem}", minutes=args.lease_minutes) if needs_lease and not args.ignore_lease else False
    last, kept, files, trace, on_fail = None, {}, [], [], []
    done, failed, t0 = 0, None, time.monotonic()

    def run_cmd(toks, no):
        a = parse_cmd([subst(x, no, v) for x in toks], no)
        for x in toks:   # ${out} and the parent folders of output paths below it exist before the command runs
            if "${out}" in x:
                out_dir.mkdir(parents=True, exist_ok=True)
                p = Path(subst(x, no, v).split("=", 1)[-1])
                if p.resolve() != out_dir.resolve():
                    p.parent.mkdir(parents=True, exist_ok=True)
        r = COMMANDS[a.cmd](dict(cfg), a)
        if isinstance(r, dict) and r.get("ok", True) is False:
            raise SwkitError(r.get("error") or f"{a.cmd} reported ok=false", EXIT_ERR, result=r)
        return r

    try:
        for no, op, t in steps:
            ts = time.monotonic()
            label = f"L{no} {op if op != 'cmd' else t[0]}"
            try:
                if op == "on-fail":
                    on_fail.append((no, t))
                    continue
                if op == "set":
                    k, val = t[0].split("=", 1)
                    if k not in cli_vars:
                        v[k] = subst(val, no, v)
                elif op == "sleep":
                    time.sleep(float(subst(t[0], no, v)))
                elif op == "expect":
                    if last is None:
                        raise SwkitError("expect: no previous result", EXIT_USAGE)
                    for x in t:
                        m = re.match(r"^([\w.-]+)(<=|>=|!=|=|<|>|~)(.*)$", x)
                        fld, cmp_, want = m.group(1), m.group(2), subst(m.group(3), no, v)
                        try:
                            have = _do_field(last, fld)
                        except KeyError:
                            raise SwkitError(f"expect {x}: the previous result has no field '{fld}'", EXIT_REFUSED,
                                             fields=sorted(last)[:30])
                        if not _do_compare(have, cmp_, want):
                            raise SwkitError(f"expect {x}: got {_do_str(have)[:120]}", EXIT_REFUSED)
                elif op in ("save", "keep"):
                    if last is None:
                        raise SwkitError(f"{op}: no previous result", EXIT_USAGE)
                    for x in t:
                        name, fld = x.split("=", 1) if "=" in x else (x.split(".")[-1], x)
                        try:
                            val = _do_field(last, fld)
                        except KeyError:
                            raise SwkitError(f"{op} {x}: the previous result has no field '{fld}'", EXIT_REFUSED,
                                             fields=sorted(last)[:30])
                        if op == "save":
                            v[name] = _do_str(val)
                        else:
                            kept[name] = val
                elif op == "retry":
                    n = int(t[0])
                    for i in range(n + 1):
                        try:
                            last = run_cmd(t[1:], no)
                            break
                        except SwkitError:
                            if i == n:
                                raise
                            time.sleep(1.0)
                elif op == "try":
                    try:
                        last = run_cmd(t, no)
                    except SwkitError as e:
                        last = {"ok": False, "error": str(e), "code": e.code}
                        trace.append(f"{label} tolerated: {str(e)[:100]}")
                        done += 1
                        continue
                else:
                    last = run_cmd(t, no)
                if op in ("cmd", "retry", "try"):
                    _do_files(last, files)
                done += 1
                trace.append(f"{label} ok {time.monotonic() - ts:.2f}s")
            except SwkitError as e:
                failed = {"line": no, "step": " ".join(([op] if op != "cmd" else []) + t), "error": str(e), "code": e.code}
                for k in ("fields", "lease"):
                    if k in e.extra:
                        failed[k] = e.extra[k]
                trace.append(f"{label} FAILED")
                break
        if failed:
            hooks = []
            for no, t in on_fail:
                try:
                    r = run_cmd(t, no)
                    _do_files(r, files)
                    hooks.append(f"L{no} ok")
                except SwkitError as e:
                    hooks.append(f"L{no} failed: {str(e)[:100]}")
            if hooks:
                failed["on_fail"] = hooks
    finally:
        if prev is not False:
            end_lease(cfg, prev)
    res = {"ok": failed is None, "recipe": str(path), "steps": n_actions, "done": done, "s": round(time.monotonic() - t0, 2)}
    if kept:
        res["kept"] = kept
    if files:
        res["files"] = files
    if failed:
        res["failed"] = failed
        res["code"] = failed["code"]
    if args.trace:
        res["trace"] = trace
    return res


def brief(v, key="", depth=0):
    """--brief: the same JSON with long parts cut. Scalars stay; strings > 160 chars are cut (errors at 400);
    lists of more than 5 scalars keep the last 3 after a '... N more' marker; lists of objects become '[N items]';
    objects nest 2 levels deep."""
    if isinstance(v, str):
        lim = 400 if key in ("error", "step") else 160
        return v if len(v) <= lim else v[:lim - 1] + "…"
    if isinstance(v, dict):
        if depth >= 2:
            return f"{{{len(v)} keys}}"
        return {k: brief(x, k, depth + 1) for k, x in v.items() if k != "note"}
    if isinstance(v, list):
        if all(not isinstance(x, (dict, list)) for x in v):
            if len(v) <= 5:
                return [brief(x, key, depth) for x in v]
            return [f"... {len(v) - 3} more"] + [brief(x, key, depth) for x in v[-3:]]
        return f"[{len(v)} items]"
    return v


def build_parser():
    ap = argparse.ArgumentParser(prog="swkit", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--brief", action="store_true", help="short JSON: long strings, lists and deep objects cut ($SWITCH_BRIEF=1)")
    ap.add_argument("--console", help="console name from consoles.json ($SWITCH_CONSOLE)")
    ap.add_argument("--host", help="console IP/hostname ($SWITCH_HOST)")
    ap.add_argument("--port", type=int)
    ap.add_argument("--token", help="auth token if the console has config/nx-autodev/token ($SWITCH_TOKEN, consoles.json \"token\")")
    ap.add_argument("--ignore-lease", action="store_true", help="act even if another owner holds the lease (ask first!)")
    ap.add_argument("--ignore-alert", action="store_true", help="act even if an ALERT file exists")
    ap.add_argument("--lease-file", action="append", metavar="PATH",
                    help="0.8.1: another tool's JSON lease ({\"owner\",\"expires\"}); reboot-class actions refuse while it names "
                         "another holder. Repeatable; also $SWKIT_LEASE_FILE and consoles.json lease_file; {console} = console name")
    ap.add_argument("--force-lease", metavar="REASON", help="reboot despite such a lease (a reason is required and reported)")
    ap.add_argument("--version", action="version", version=VERSION)
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("info", help="version, build features, running title, sysinfo, lease/alert state")
    p.add_argument("--expect-kit", metavar="VER", help="per-arm check: exit 5 unless the console runs exactly this kit "
                                                         "version (e.g. 0.8.5); prints one 'kit=<have> expect=<want>' line")
    p = sp.add_parser("sysinfo", help="firmware, Atmosphere, hw, battery, perf mode, temperature, heap, launches, wakes")
    p.add_argument("--wake-rate", type=float, default=0, metavar="S", help="also measure the sysmodule's idle wakes/s over S s")
    p = sp.add_parser("shot", help="save a JPEG screenshot")
    p.add_argument("output")
    p = sp.add_parser("grid", help="160x90 block-colour grid (PNG or raw RGB)")
    p.add_argument("output", nargs="?")
    p.add_argument("--scale", type=int, default=4)
    p = sp.add_parser("pixel", help="block colour at x y [x y ...] (1280x720 coordinates, 8 px resolution)")
    p.add_argument("coords", type=int, nargs="+")
    p = sp.add_parser("screen", help="classify the current screen (home/tile, hbmenu, dialog, error, start, lock3, picker, dark, other)")
    p.add_argument("--output", help="also save the grid as PNG")
    p.add_argument("--settle", type=float, default=0, metavar="S",
                   help="re-read until two frames agree (class, tile, image) for up to S s; use before acting on `dialog`")
    sp.add_parser("hash", help="64-bit difference hash of the screen")
    sp.add_parser("focus", help="0.7.0: what is in front (app|home|applet|asleep|none) from console state")
    p = sp.add_parser("grcprobe", help="0.8.2: count grc:d video/audio packets for N s (capture diagnosis)")
    p.add_argument("stream", choices=("video", "audio"))
    p.add_argument("seconds", type=int, nargs="?", default=5)
    p.add_argument("--no-begin", action="store_true", help="never call grcdBegin (refuse if none is recorded this boot)")
    p.add_argument("--begin-none", action="store_true", help="0.8.10 test: never call grcdBegin, no check (fresh boot: forces a blocking Transfer to test abandon)")
    p.add_argument("--force", action="store_true", help="0.8.10 test (audio): skip the title / NACP checks; on HOME Transfer blocks and is abandoned")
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
    p = sp.add_parser("get", help="download an SD file, or a whole folder (recursive) into LOCAL")
    p.add_argument("remote")
    p.add_argument("local")
    p.add_argument("--force", action="store_true", help="allow Nintendo/, emummc/, backup/, config/nx-autodev/")
    p = sp.add_parser("tail", help="last lines of an SD text file; --follow streams new text as it is written")
    p.add_argument("remote")
    p.add_argument("--lines", "-n", type=int, default=20)
    p.add_argument("--bytes", type=int, default=64 << 10, help="how much of the file end to read for --lines (default 64 KiB)")
    p.add_argument("--follow", "-f", action="store_true")
    p.add_argument("--interval", type=float, default=0.5, help="poll interval with --follow (s)")
    p.add_argument("--duration", type=float, default=0, help="stop following after S seconds (0 = until Ctrl+C)")
    p.add_argument("--out", help="also append the text to this local file")
    p.add_argument("--force", action="store_true")
    p = sp.add_parser("put", help="upload a file to the SD card (atomic rename)")
    p.add_argument("local")
    p.add_argument("remote", help="destination path; ending in / keeps the file name")
    p.add_argument("--force", action="store_true", help="allow atmosphere/, bootloader/, Nintendo/, emummc/")
    p = sp.add_parser("sync", help="upload the files of a local folder that differ on an SD folder (size / SHA-256)")
    p.add_argument("local")
    p.add_argument("remote", help="SD folder, e.g. switch/mygame")
    p.add_argument("--verify", action="store_true", help="hash every same-size file on the console (ignore the manifest)")
    p.add_argument("--size-only", action="store_true", help="compare sizes only (no hashing at all)")
    p.add_argument("--delete", action="store_true", help="also delete remote files that are not in the local folder")
    p.add_argument("--dry", action="store_true", help="list what would be uploaded / deleted")
    p.add_argument("--force", action="store_true", help="allow protected folders")
    p = sp.add_parser("rm", help="delete an SD file or an empty folder")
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
    p = sp.add_parser("setup", help="first run: read hekate entries / NAND mode / reboot chain, pick the reboot entry ")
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
    p.add_argument("--out", help="run folder (log, screenshots)")
    p.add_argument("--perf-every", type=float, default=0, help="telemetry sample every N s into perf.csv (clocks / temps / battery; no capture)")
    p.add_argument("--elf", help="symbols for crash backtraces (default: the .elf next to the .nro)")
    p.add_argument("--no-crash", action="store_true", help="don't look for Atmosphere crash reports after the run")
    p.add_argument("--reboot-after", type=int, default=0, metavar="N", help="reboot first when the console has N+ launches since boot")
    p.add_argument("--clip-on-crash", action="store_true",
                   help="opt-in: keep the last --clip-seconds of screen in memory, save crash_clip.mp4 when the app crashes "
                        "(costs the app ~0.6 %% frame time at 5 fps)")
    p.add_argument("--clip-always", action="store_true", help="like --clip-on-crash, but save clip.mp4 after every run")
    p.add_argument("--clip-fps", type=float, default=5.0)
    p.add_argument("--clip-seconds", type=float, default=10.0)
    p = sp.add_parser("mux", help="PC-wide nxlink stdio listener: status | start | stop | register | refresh | unregister")
    p.add_argument("action", nargs="?", default="status", choices=("status", "start", "stop", "register", "refresh", "unregister"))
    p.add_argument("--log", help="register: file that receives the console's stdio (unregister: only if it still points here)")
    p.add_argument("--ttl", type=float, default=900, help="register / refresh: lease in s (keeps an auto-stop mux alive)")
    p.add_argument("--ip", help="register / refresh / unregister: console IP instead of --console / --host")
    p.add_argument("--idle-exit", type=float, default=3600, help="start: stay-up mode, exit after S s without a stream (0 = never)")
    p = sp.add_parser("perf", help="telemetry: CPU/GPU/EMC clocks, SoC/PCB temperature, battery current (no capture)")
    p.add_argument("--every", type=float, default=1.0)
    p.add_argument("--duration", type=float, default=10.0)
    p.add_argument("--out", help="CSV file (default: <state>/perf/...)")
    sp.add_parser("resources", help="kernel resources in use: System group (sessions, events, threads, memory) + applet pool")
    p = sp.add_parser("led", help="HOME-button LED. The console runs it by itself (0.6.9: fast blink = transfer, slow fade = "
                                       "PC activity, off = idle); a state here pins it until `led auto`")
    p.add_argument("state", nargs="?", default="auto", choices=LED_STATES)
    p = sp.add_parser("settings", help="show unattended-use settings; --auto-sleep never disables Auto-Sleep (ask the user first)")
    p.add_argument("--auto-sleep", help="handheld Auto-Sleep: " + " | ".join(HANDHELD_PLANS) + " (or a raw value 0-7)")
    p.add_argument("--docked-sleep", help="docked (TV) Auto-Sleep: " + " | ".join(CONSOLE_PLANS) + " (or a raw value 0-7)")
    p = sp.add_parser("diff", help="compare the live screen with a reference PNG (from `swkit grid ref.png`); read-only")
    p.add_argument("reference")
    p.add_argument("--mask", action="append", metavar="X0,Y0,X1,Y1", help="ignore this area (1280x720 pixels); repeatable")
    p.add_argument("--threshold", type=int, default=24, help="per-pixel channel difference that counts as changed (0-255)")
    p.add_argument("--max-changed", type=float, default=2.0, help="match when at most this %% of pixels changed")
    p.add_argument("--fail", action="store_true", help="exit non-zero when it doesn't match")
    p.add_argument("--save", help="also write the current grid as PNG")
    p.add_argument("--heatmap", help="write a PNG with changed pixels in red")
    p = sp.add_parser("clip", help="record the screen into an MP4 (ffmpeg) + JPEG frames, ~30 fps over Wi-Fi")
    p.add_argument("output", help="out.mp4")
    p.add_argument("--seconds", type=float, default=10.0)
    p.add_argument("--fps", type=float, default=0, help="cap the capture rate (0 = as fast as the link allows)")
    p.add_argument("--frames", help="folder for the JPEG frames (kept); default: <output>_frames, deleted after encoding")
    p.add_argument("--keep-frames", action="store_true")
    p.add_argument("--frames-only", action="store_true", help="no ffmpeg, keep the frames")
    p.add_argument("--perf", type=float, default=0, metavar="S",
                   help="telemetry every S s (clocks / temps / battery): <out>.perf.csv + .srt, muxed as a subtitle track")
    p.add_argument("--audio", action="store_true", help="0.8.0: also record the console audio (grc:d) into <out>.wav, muxed as AAC")
    p.add_argument("--audio-core", type=int, default=2, choices=range(4), help="console core of the audio reader (default 2)")
    p = sp.add_parser("audio", help="0.8.0: record what the console plays (running title's final mix) into a WAV, 48 kHz s16 stereo")
    p.add_argument("output", help="out.wav")
    p.add_argument("--seconds", type=float, default=10.0, help="1-600")
    p.add_argument("--core", type=int, default=2, choices=range(4), help="console core of the reader thread (default 2, off core 3)")
    p.add_argument("--prio", type=int, default=44, help="reader thread priority 44-63 (63 = lowest; default 44 since 0.8.7)")
    p.add_argument("--preroll", default="auto", metavar="auto[:S]|S",
                   help="auto (default; S = max wait, 20): drop leading silence until the first sound, then keep --seconds; "
                        "a number: record that many extra seconds and discard them. grc:d sometimes starts silent (up to 11.6 s seen)")
    p.add_argument("--force", action="store_true", help="try even when the title's NACP cannot be read (grc:d hangs if capture is off)")
    p.add_argument("--no-begin", action="store_true", help="never call grcdBegin (refuses unless one is recorded for this boot)")
    p.add_argument("--raw", action="store_true",
                   help="receiver only writes the stream to <out>.raw; WAV, pre-roll and levels are made from it afterwards")
    p = sp.add_parser("doctor", help="check everything that breaks unattended use (console settings, reboot setup, firewall)")
    p.add_argument("--no-net", action="store_true", help="skip the console -> PC connection test")
    p.add_argument("--launch-warn", type=int, default=60)
    p = sp.add_parser("wake", help="wake a dark console with HOME (retries), --unlock also clears Start / Screen Lock")
    p.add_argument("--tries", type=int, default=4)
    p.add_argument("--unlock", action="store_true")
    p = sp.add_parser("symbolize", help="backtrace of an Atmosphere crash report with addr2line")
    p.add_argument("report")
    p.add_argument("--elf", required=True)
    p.add_argument("--module", help="module name in the report (default: the module of PC)")
    p = sp.add_parser("macro", help="play / record timed input sequences (record: the physical controllers)")
    p.add_argument("action", choices=("play", "record"))
    p.add_argument("file")
    p.add_argument("--speed", type=float, default=1.0)
    p.add_argument("--dry", action="store_true", help="play: parse only")
    p.add_argument("--duration", type=float, default=30.0, help="record: seconds")
    p.add_argument("--hz", type=float, default=30.0, help="record: polls per second")
    sp.add_parser("close", help="close the running title (HOME, X, verified close dialog, A)")
    p = sp.add_parser("launch", help="launch the HOME tile on the console: verifies HOME + tile, R held + A -> hbmenu")
    p.add_argument("--tile", type=int, help="tile index 0-5 (default: consoles.json 'tile', else 0)")
    p.add_argument("--title", help="16-digit title id: finds its HOME tile (sysmodule 0.6.8+), selects it, launches, "
                                   "checks the started title")
    p.add_argument("--no-override", action="store_true", help="plain A: start the game itself instead of hbmenu")
    p = sp.add_parser("install-sysmodule", help="update the nx-autodev sysmodule (upload exefs.nsp, optionally reboot)")
    p.add_argument("nsp")
    p.add_argument("--reboot", action="store_true", help="reboot afterwards (uses consoles.json reboot settings)")
    reboot_opts(p)
    p = sp.add_parser("bench", help="measure command latency")
    p.add_argument("--reps", type=int, default=5)
    p = sp.add_parser("do", help="run a step file (one swkit command per line + set/sleep/retry/try/expect/save/keep/on-fail), "
                                 "one short JSON result")
    p.add_argument("file")
    p.add_argument("--var", action="append", metavar="NAME=VALUE", help="set ${NAME} (wins over `set` in the file); repeatable")
    p.add_argument("--out", help="folder for ${out} (default: <state>/do/<file>_<timestamp>)")
    p.add_argument("--dry", action="store_true", help="check every step, touch nothing")
    p.add_argument("--trace", action="store_true", help="add one short line per step to the result")
    p.add_argument("--lease-minutes", type=int, default=30)
    return ap


COMMANDS = {
    "info": cmd_info, "sysinfo": cmd_sysinfo, "shot": cmd_shot, "grid": cmd_grid, "pixel": cmd_pixel, "screen": cmd_screen,
    "hash": cmd_hash, "focus": cmd_focus, "grcprobe": cmd_grcprobe, "audio": cmd_audio, "wait": cmd_wait, "press": cmd_press, "stick": cmd_stick, "touch": cmd_touch, "ls": cmd_ls,
    "get": cmd_get, "tail": cmd_tail, "put": cmd_put, "sync": cmd_sync, "rm": cmd_rm, "crashes": cmd_crashes, "lease": cmd_lease, "alert": cmd_alert,
    "reboot": cmd_reboot, "recover": cmd_recover, "run": cmd_run, "close": cmd_close, "launch": cmd_launch, "setup": cmd_setup, "install-sysmodule": cmd_install,
    "bench": cmd_bench, "mux": cmd_mux, "perf": cmd_perf, "doctor": cmd_doctor, "wake": cmd_wake, "symbolize": cmd_symbolize,
    "macro": cmd_macro, "clip": cmd_clip, "diff": cmd_diff, "settings": cmd_settings, "resources": cmd_resources,
    "do": cmd_do, "led": cmd_led,
}
NO_CONSOLE = ("mux", "symbolize")


def _fan_paths(args) -> dict:
    """Output paths of a command run on several consoles -> function(name) giving that console's own path, so the
    children never write the same file: folders get a <name> subfolder, files get .<name> before the extension."""
    folder = lambda v: (lambda n: str(Path(v) / n))
    file_ = lambda v: (lambda n: str(Path(v).with_name(f"{Path(v).stem}.{n}{Path(v).suffix}")))
    rules = {"run": [("out", "dir")], "crashes": [("fetch", "dir")], "reboot": [("frames", "dir")],
             "install-sysmodule": [("frames", "dir")], "shot": [("output", "file")], "grid": [("output", "file")],
             "screen": [("output", "file")], "perf": [("out", "file")], "tail": [("out", "file")], "clip": [("output", "file"), ("frames", "dir")], "audio": [("output", "file")],
             "diff": [("save", "file"), ("heatmap", "file")], "get": [("local", "getlocal")]}
    if args.cmd == "macro" and args.action == "record":
        rules["macro"] = [("file", "file")]
    out = {}
    for dest, kind in rules.get(args.cmd, []):
        v = getattr(args, dest, None)
        if not v:
            continue
        if kind == "getlocal":
            kind = "dir" if (Path(v).is_dir() or v.endswith(("/", "\\"))) else "file"
        out[v] = folder(v) if kind == "dir" else file_(v)
    return out


def fan_out(argv, args, names):
    """--console a,b: the same command on every console in parallel (one child process each); one JSON with all results.
    Output files / folders are made per console (see _fan_paths)."""
    import threading
    results, codes = {}, {}
    paths = _fan_paths(args)

    def one(name):
        a, i = [], 0
        while i < len(argv):
            x = argv[i]
            if x == "--console":
                a += ["--console", name]
                i += 2
                continue
            if x.startswith("--console="):
                a.append(f"--console={name}")
            elif "=" in x and x.startswith("--") and x.split("=", 1)[1] in paths:
                k, v = x.split("=", 1)
                a.append(f"{k}={paths[v](name)}")
            elif x in paths:
                a.append(paths[x](name))
            else:
                a.append(x)
            i += 1
        p = subprocess.run([sys.executable, str(Path(__file__).resolve())] + a, capture_output=True, text=True)
        try:
            results[name] = json.loads(p.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            results[name] = {"ok": False, "error": (p.stderr or p.stdout)[-500:]}
        codes[name] = p.returncode

    th = [threading.Thread(target=one, args=(n,)) for n in names]
    for t in th:
        t.start()
    for t in th:
        t.join()
    ok = all(c == 0 for c in codes.values())
    print(json.dumps({"ok": ok, "cmd": args.cmd, "consoles": names, "codes": codes, "results": results}, default=str))
    return EXIT_OK if ok else max(codes.values())


def main(argv=None):
    ap = build_parser()
    argv = list(sys.argv[1:] if argv is None else argv)
    args = ap.parse_args(argv)
    short = args.brief or os.environ.get("SWITCH_BRIEF") == "1"
    if args.console and "," in args.console and args.cmd not in NO_CONSOLE:
        return fan_out(argv, args, [n.strip() for n in args.console.split(",") if n.strip()])
    try:
        cfg = {"name": None} if args.cmd in NO_CONSOLE else resolve_console(args)   # PC-only commands need no console
        global _TOKEN
        _TOKEN = args.token or os.environ.get("SWITCH_TOKEN") or cfg.get("token") or None
        out = COMMANDS[args.cmd](cfg, args)
        out.setdefault("cmd", args.cmd)
        out.setdefault("console", cfg["name"])
        print(json.dumps(brief(out) if short else out, default=str))
        if not out.get("ok", True):
            return (out.get("code") if args.cmd == "do" else None) or EXIT_ERR   # do: the failed step's exit code
        return EXIT_OK
    except SwkitError as e:
        err = {"ok": False, "cmd": args.cmd, "error": str(e), "code": e.code, **e.extra}
        print(json.dumps(brief(err) if short else err, default=str))
        return e.code
    except KeyboardInterrupt:
        print(json.dumps({"ok": False, "cmd": args.cmd, "error": "interrupted"}))
        return 130
    except Exception as e:   # the JSON contract holds even for unexpected errors (agents parse stdout)
        print(json.dumps({"ok": False, "cmd": args.cmd, "error": f"{type(e).__name__}: {e}"}))
        return EXIT_ERR


if __name__ == "__main__":
    sys.exit(main())
