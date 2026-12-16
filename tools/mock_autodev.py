#!/usr/bin/env python3
"""Fake nx-autodev sysmodule for offline tests of scripts and agents (no console needed).

  python mock_autodev.py [--port 6000] [--title TID] [--jpeg frame.jpg] [--sd DIR]

Replies like the nx-autodev sysmodule (screenGrid / pixelAt / pixelPeekBin / sysinfo / fileList / fileGet /
filePut / fileHash / fileDel / rebootCaps / `rebootTo ... dry`; paths use %XX escapes).
--jpeg: frame served by pixelPeek / pixelPeekBin (default: a 1x1 white JPEG). screenGrid serves State.grid
(default: a black 160x90 grid).
--sd: folder that stands in for the SD card (default: a temp folder).
Input commands are accepted silently. Every received line is echoed to stderr.
"""
import argparse
import hashlib
import os
import socket
import socketserver
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

JPEG_1PX = bytes.fromhex(
    "ffd8ffe000104a46494600010100000100010000ffdb004300080606070605080707070909080a0c140d0c0b0b0c1912130f141d1a1f1e1d1a1c1c"
    "20242e2720222c231c1c2837292c30313434341f27393d38323c2e333432ffc0000b080001000101011100ffc4001f00000105010101010101000000"
    "00000000000102030405060708090a0bffc400b5100002010303020403050504040000017d01020300041105122131410613516107227114328191a1"
    "082342b1c11552d1f02433627282090a161718191a25262728292a3435363738393a434445464748494a535455565758595a636465666768696a7374"
    "75767778797a838485868788898a92939495969798999aa2a3a4a5a6a7a8a9aab2b3b4b5b6b7b8b9bac2c3c4c5c6c7c8c9cad2d3d4d5d6d7d8d9dae1"
    "e2e3e4e5e6e7e8e9eaf1f2f3f4f5f6f7f8f9faffda0008010100003f00fbfcffd9")
T0 = time.time()
PROTECTED = ("atmosphere/", "bootloader/", "nintendo/", "emummc/", "config/nx-autodev/",
             "payload.bin", "boot.dat", "boot.ini", "exosphere.ini", "hbmenu.nro")
READ_PROTECTED = ("nintendo/", "emummc/", "backup/", "config/nx-autodev/")


def _kv(v):   # numeric version compare ("0.8.10" > "0.8.9")
    return tuple(int(x) for x in str(v).split(".") if x.isdigit())

class State:
    title = ""
    jpeg = JPEG_1PX
    sd = None
    token = None
    kit = "0.6.9"   # version reported by rebootCaps
    grcd_gen = 0      # 0.8.10: abandoned grc:d audio sessions this boot
    led = "off"     # 0.6.8 HOME LED state
    grid = None   # (w, h, rgb) served by screenGrid / pixelAt / screenClass (default: black 160x90)
    boot = ["BOOT hw=mariko mode=sys autoboot=1 autoboot_list=0 reboot_payload=none reboot_fn=payload emummc_ini=0",
            "ENTRY list=0 n=1 nand=sys forced=0 stock=0 kips=- name=CFW (sysMMC)"]   # bootInfo reply (tests)
    inputs = []
    launches = 3          # 0.5.0 launch counter (perfStat / sysCheck / sysinfo)
    sleep_handheld = 5    # 5 = Never
    sleep_console = 5
    sessions = 500        # resStat system sessions in use
    input_seq = []        # inputState replies: (buttons, lx, ly[, seen]) per poll
    video_capture = 2     # 0.8.0: NACP video_capture (0x3035) of the running title (0 = audioStream refused)
    screenshot = 0        # 0.8.3: NACP screenshot (0x3034); kits 0.8.0-0.8.2 read this byte as video_capture

    @classmethod
    def vc(cls):
        return cls.video_capture if _kv(cls.kit) >= _kv("0.8.3") else cls.screenshot
    audio_begun = False   # 0.8.0: grc:d Begin done this boot
    audio_silent = False  # 0.8.5: deliver all-zero PCM (grc:d digital silence seen on the OLED)
    busy_left = 0         # 0.8.5: refuse this many connects with "ERR busy" (kit over its client cap)


def _grid():
    return State.grid or (160, 90, bytes(160 * 90 * 3))


def _unesc(rel):
    """%XX decode like the sysmodule's ax_unesc; None on a bad escape or a control character."""
    out, i = bytearray(), 0
    b = rel.encode("utf-8", "surrogateescape")
    while i < len(b):
        if b[i] == 0x25:
            try:
                out.append(int(b[i + 1:i + 3].decode("ascii"), 16))
            except ValueError:
                return None
            if len(b[i + 1:i + 3]) != 2:
                return None
            i += 3
        else:
            out.append(b[i])
            i += 1
    if any(c < 0x20 for c in out):
        return None
    return out.decode("utf-8", "replace")


def _safe(rel):
    rel = _unesc(rel) if rel else None
    if not rel or rel.startswith("/") or ".." in rel or "\\" in rel or ":" in rel:
        return None
    return os.path.join(State.sd, *rel.split("/"))


def _match(rel, lst):
    r = rel.lower()
    return any((r.startswith(x) or r == x.rstrip("/")) if x.endswith("/") else r == x for x in lst)


def _prot(rel):
    return _match(_unesc(rel) or rel, PROTECTED)


def _rprot(rel):
    return _match(_unesc(rel) or rel, READ_PROTECTED)


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        authed = False
        if State.busy_left > 0:   # 0.8.5 cap: the kit answers the newcomer and closes it
            State.busy_left -= 1
            self.wfile.write(b"ERR busy: 8 clients active, retry\n")
            self.wfile.flush()
            return

        def reply(x):
            data = x if isinstance(x, bytes) else x.encode("utf-8") + b"\n"
            self.wfile.write(data)
            self.wfile.flush()

        while True:
            raw = self.rfile.readline()
            if not raw:
                return
            line = raw.decode("ascii", "replace").strip()
            print("mock <-", repr(line[:80]), file=sys.stderr)
            if line == "":
                continue
            parts = line.split()
            cmd, a = parts[0], parts[1:]
            if cmd == "auth":
                if not State.token:
                    authed = True
                    reply("OK no token")
                elif a == [State.token]:
                    authed = True
                    reply("OK")
                else:
                    reply("ERR auth (connection closed)")
                    return
                continue
            if State.token and not authed and cmd != "getVersion":
                reply("ERR auth required")
                continue
            if cmd == "getVersion":
                reply("2.5")
            elif cmd == "getTitleID":
                reply(State.title or "0000000000000000")
            elif cmd == "pixelPeek":
                reply(State.jpeg.hex().upper())
            elif cmd in ("click", "press", "release", "setStick", "touch", "touchDraw", "detachController"):
                State.inputs.append(line)
            elif cmd == "pixelPeekBin":
                reply(b"JPG %d\n" % len(State.jpeg) + State.jpeg)
            elif cmd == "screenGrid":
                w, h, rgb = _grid()
                reply(b"GRID %d %d\n" % (w, h) + rgb)   # mock: full grid only
            elif cmd == "screenTiming":
                reply("TIMING capture_us=1 decode_us=1 jpeg=%d rc=0 grid=160x90" % len(State.jpeg))
            elif cmd == "pixelAt":
                w, h, rgb = _grid()
                out = []
                for x, y in zip(a[::2], a[1::2]):
                    i = ((int(y) // 8) * w + int(x) // 8) * 3
                    out.append("%02X%02X%02X" % tuple(rgb[i:i + 3]) if 0 <= i < len(rgb) else "ERR")
                reply(" ".join(out))
            elif cmd == "sysinfo":
                reply("SYSINFO fw=22.5.0 ams=1.10.0 hw=mariko uptime=%d battery=100 charger=1 perf=0 temp_mc=40000 "
                      "heap_free=70000 heap_used=1270000 title=%s launches=%d watchdog=0 wakes=%d"
                      % (int(time.time() - T0 + 600), (State.title or "0" * 16).lower(), State.launches,
                         int((time.time() - T0) * 0.2) + 10))
            elif cmd == "rebootCaps":
                reply("rebootTo 1 <entry> <list> [dry] [nounlock] [payload] [kipmatch=s] [hw=s] [nandany] [chainok] bootInfo uptime=%d kit=%s auth=%d memory=0"
                      % (int(time.time() - T0 + 600), State.kit, 1 if State.token else 0))
            elif cmd == "screenClass":
                import swkit
                st = swkit.classify(*_grid())
                cls = {"dark": "black", "start": "start", "home": "home", "dialog": "dialog", "picker": "picker",
                       "lock3": "lock3"}.get(st["screen"], "other")
                reply("CLASS %s tile=%d" % (cls, -1 if st["tile"] is None else st["tile"]))
            elif cmd == "launchTile":
                import swkit
                st = swkit.classify(*_grid())
                want = int(a[0]) if a and a[0].isdigit() else -1
                if State.title:
                    reply("ERR an application is running (close it first); no input sent")
                elif st["screen"] != "home" or st["tile"] != want:
                    reply("ERR not on HOME with tile %d selected (class %s tile=%d); no input sent"
                          % (want, st["screen"], -1 if st["tile"] is None else st["tile"]))
                else:
                    State.inputs.append(line)
                    State.title = "0100000000010000"
                    reply("OK pid=123 title=%s ms=900 override=%d picker=0" % (State.title, 0 if "none" in a else 1))
            elif cmd == "bootInfo":
                for ln in State.boot:
                    reply(ln)
                reply("END %d" % sum(1 for x in State.boot if x.startswith("ENTRY")))
            elif cmd == "perfStat":   # 0.5.0
                reply("PERF cpu_hz=1020000000 gpu_hz=768000000 emc_hz=1600000000 soc_mc=41500 pcb_mc=38250 battery=100 charger=1 "
                      "batt_ma=-850 batt_avg_ma=-830 batt_mv=4100 fuel_gauge=1 perf=0 launches=%d title=%s uptime=%d us=5800"
                      % (State.launches, (State.title or "0" * 16).lower(), int(time.time() - T0 + 600)))
            elif cmd == "focus" and _kv(State.kit) >= _kv("0.7.0"):   # 0.7.0: title in front when one runs, else HOME
                reply("FOCUS state=%s app=%s front=%s" % ("app" if State.title else "home", (State.title or "0" * 16).lower(),
                      (State.title or "0100000000001000").lower()))
            elif cmd == "grcProbe" and _kv(State.kit) >= _kv("0.8.2"):   # 0.8.2: packet counts only
                secs = int(a[1]) if len(a) > 1 and a[1].isdigit() else 0
                if not a or a[0] not in ("video", "audio") or not 1 <= secs <= 30:
                    reply("ERR grcProbe video|audio <seconds 1-30> [begin=auto|skip]")
                elif not State.title:
                    reply("ERR no title running")
                elif "begin=skip" in a and not State.audio_begun:
                    reply("ERR begin=skip but no grcdBegin is recorded for this boot (Transfer would block)")
                elif State.vc() == 0:
                    reply("ERR title %s has video capture off (NACP 0x3034=0)" % State.title.lower())
                else:
                    begun = "proc" if State.audio_begun else "new"
                    State.audio_begun = True
                    pk = secs * (30 if a[0] == "video" else 47)
                    ab = 0
                    if "begin=none" in a and a[0] == "audio" and _kv(State.kit) >= _kv("0.8.10"):   # blocked Transfer, abandoned
                        pk, ab, begun = 0, 1, "none"; State.grcd_gen += 1
                    reply("GRCPROBE stream=%s seconds=%d pkts=%d bytes=%d rc=0x0 stuck=0 begun=%s vc=%d title=%s"
                          % (a[0], secs, pk, pk * 4096, begun, State.vc(), State.title.lower())
                          + (" abandoned=%d gen=%d" % (ab, State.grcd_gen) if _kv(State.kit) >= _kv("0.8.10") else ""))
            elif cmd == "audioStream" and _kv(State.kit) >= _kv("0.8.0"):   # 0.8.0: 1 kHz sine, chunked like the sysmodule
                secs = int(a[0]) if a and a[0].isdigit() else 0
                kv = dict(x.split("=", 1) for x in a[1:] if "=" in x)
                if not 1 <= secs <= 600:
                    reply("ERR audioStream <seconds 1-600> [core=0-3] [prio=44-63] [force]")
                elif not State.title:
                    reply("ERR no title running")
                elif kv.get("begin") == "skip" and not State.audio_begun:
                    reply("ERR begin=skip but no grcdBegin is recorded for this boot (Transfer would block)")
                elif State.vc() == 0:
                    reply("ERR title %s has video capture off (NACP 0x3034=0): grc:d gives no audio" % State.title.lower())
                else:
                    import math
                    import struct as _st
                    begun = "boot" if State.audio_begun else "new"
                    State.audio_begun = True
                    reply("AUDIO rate=48000 ch=2 bits=16 seconds=%d core=%s begun=%s" % (secs, kv.get("core", "2"), begun))
                    frame = b"".join(_st.pack("<hh", v, v) for v in
                                     (int(8000 * math.sin(2 * math.pi * 1000 * i / 48000)) for i in range(48)))
                    total, pkts = secs * 192000, 0
                    chunk = frame * (0x1000 // len(frame)) + frame[:0x1000 % len(frame)]
                    if State.audio_silent:
                        chunk = bytes(len(chunk))
                    sent = 0
                    while sent < total:
                        k = min(len(chunk), total - sent)
                        reply(_st.pack("<I", k) + chunk[:k])
                        sent += k
                        pkts += 1
                    reply(_st.pack("<I", 0))
                    reply("AUDIO END bytes=%d pkts=%d frames=%d drops=0 ts0=1000 ts1=%d rc=0x0 stuck=0"
                          % (sent, pkts, sent // 4, 1000 + secs * 1000000)
                          + (" ring_hi=8192 send_max_ms=12 send_slow=0 send_ms=40 full_ms=0 gaps=1 tl=%d" % secs
                             if _kv(State.kit) >= _kv("0.8.9") else "")
                          + (" abandoned=0 gen=%d" % State.grcd_gen if _kv(State.kit) >= _kv("0.8.10") else ""))
                    if _kv(State.kit) >= _kv("0.8.9"):   # one synthetic gap at 1.0 s in the kept stream (192000 bytes), 4096 bytes long
                        reply("AUDIO TL " + "".join("%d,0,8,12,3;" % i for i in range(secs)))
                        reply("AUDIO GAPS 192000:4096,")
                        reply("AUDIO DONE")
                    return   # the sysmodule closes the stream connection
            elif cmd == "appTiles":   # 0.6.8: ns record order; tile 0 = the title launchTile starts in the mock
                reply("TILES n=3 0100000000010000 0100000000020000 0100000000030000")
            elif cmd == "led":   # 0.6.8
                if a and a[0] in ("auto", "off", "on", "slow", "fast", "triple", "game", "attention"):
                    State.led = a[0]
                    reply("OK led=%s pads=1 set=1" % a[0])
                else:
                    reply("ERR led auto|off|on|slow|fast|triple|game|attention")
            elif cmd == "sysCheck":
                reply("CHECK sleep_handheld=%d sleep_console=%d screen_lock=1 theme=0 sd_free=50000000000 sd_total=128000000000 "
                      "launches=%d uptime=%d" % (State.sleep_handheld, State.sleep_console, State.launches, int(time.time() - T0 + 600)))
            elif cmd == "resStat":   # 0.6.1
                reply("RES sys_mem=400000000/536870912 sys_threads=600/800 sys_events=700/900 sys_tmem=150/200 sys_sessions=%d/1200 "
                      "applet_mem=0 applet_threads=0 applet_events=0 applet_tmem=0 applet_sessions=0 launches=%d"
                      % (State.sessions, State.launches))
            elif cmd == "setSleep":   # 0.6.0
                h, k = int(a[0]), int(a[1])
                oh, ok_ = State.sleep_handheld, State.sleep_console
                if h >= 0:
                    State.sleep_handheld = h
                if k >= 0:
                    State.sleep_console = k
                reply("OK sleep_handheld=%d->%d sleep_console=%d->%d" % (oh, State.sleep_handheld, ok_, State.sleep_console))
            elif cmd == "netTest":   # really connects, like the sysmodule (tests the PC's listener)
                try:
                    with socket.create_connection((a[0], int(a[1])), timeout=3) as s2:
                        s2.sendall(("nx-autodev netTest %s\n" % (a[2] if len(a) > 2 else "-")).encode())
                    reply("OK connected ms=1 sent=1")
                except OSError as e:
                    reply("ERR connect errno=%s ms=1" % getattr(e, "errno", "?"))
            elif cmd == "inputState":
                b, lx, ly, *seen = State.input_seq.pop(0) if State.input_seq else (0, 0, 0)
                reply("INPUT buttons=0x%x seen=0x%x lx=%d ly=%d rx=0 ry=0" % (b, b | (seen[0] if seen else 0), lx, ly))
            elif cmd == "rebootTo":
                if "dry" in a:
                    reply("[reboot] GUARD ok (mock)")
                    reply("[reboot] dry: not rebooting")
                else:
                    reply("[reboot] no reboot (mock refuses real reboots)")
            elif cmd == "fileList":
                if a and _rprot(a[0]) and "force" not in a[1:]:
                    reply("ERR protected path (add force)")
                    continue
                p = _safe(a[0]) if a else State.sd
                if not p or not os.path.isdir(p):
                    reply("ERR cannot open")
                    continue
                names = sorted(os.listdir(p))
                for n in names:
                    fp = os.path.join(p, n)
                    reply(("D - %s" % n) if os.path.isdir(fp) else ("F %d %s" % (os.path.getsize(fp), n)))
                reply("END %d" % len(names))
            elif cmd == "fileGet":
                if a and _rprot(a[0]) and "force" not in a[1:]:
                    reply("ERR protected path (add force)")
                    continue
                p = _safe(a[0]) if a else None
                if not p or not os.path.isfile(p):
                    reply("ERR cannot open")
                    continue
                data = open(p, "rb").read()
                kv = dict(x.split("=", 1) for x in a[1:] if "=" in x)   # 0.6.0: off= / max=
                off = min(max(int(kv.get("off", 0)), 0), len(data))
                part = data[off:]
                if "max" in kv:
                    part = part[:int(kv["max"])]
                reply(b"FILE %d size=%d\n" % (len(part), len(data)) + part)
            elif cmd == "filePut":
                if not (2 <= len(a) <= 3) or not a[1].isdigit() or (len(a) == 3 and a[2] != "force"):
                    reply("ERR filePut <path> <size> [force] (connection closed)")   # 0.3.2: framing error closes the client
                    return
                n = int(a[1])
                p = _safe(a[0])
                if n > 1 << 40:
                    reply("ERR size too large (connection closed)")
                    return
                if not p:   # 0.5.1: refused before the payload, the client is dropped
                    reply("ERR bad path (connection closed)")
                    return
                if _prot(a[0]) and "force" not in a[2:]:
                    reply("ERR protected path (add force) (connection closed)")
                    return
                data = self.rfile.read(n)
                if len(data) != n:
                    reply("ERR payload incomplete (connection closed)")
                    return
                else:
                    os.makedirs(os.path.dirname(p), exist_ok=True)
                    open(p, "wb").write(data)
                    reply("OK %d sha256=%s total_us=1 rx_us=1 wait_us=0 wr_us=1 alloc_us=0 thread=%d" % (n, hashlib.sha256(data).hexdigest(), n > 256000))
            elif cmd == "fileHash":
                if not a:
                    reply("ERR fileHash <path> [<path> ...]")
                    continue
                for rel in a:
                    p = _safe(rel)
                    if p and os.path.isfile(p):
                        data = open(p, "rb").read()
                        reply("%s %d %s" % (hashlib.sha256(data).hexdigest(), len(data), _unesc(rel)))
                    else:
                        reply("- -1 %s" % (_unesc(rel) or rel))
                reply("END %d us=1" % len(a))
            elif cmd == "fileDel":
                p = _safe(a[0]) if a else None
                if not p:
                    reply("ERR bad path")
                elif _prot(a[0]) and "force" not in a[1:]:
                    reply("ERR protected path (add force)")
                elif os.path.isdir(p):   # 0.5.2: empty folders only
                    if os.listdir(p):
                        reply("ERR folder not empty")
                    else:
                        os.rmdir(p)
                        reply("OK dir")
                elif not os.path.isfile(p):
                    reply("ERR not found")
                else:
                    os.remove(p)
                    reply("OK")


def configure(title="", jpeg=None, sd=None, token=None):
    State.title, State.token = title, token
    State.jpeg = jpeg or JPEG_1PX
    State.sd = sd or tempfile.mkdtemp(prefix="mock-sd-")
    State.inputs = []
    State.grid = None


def start_in_thread(port=0, **kw):
    """For tests: start on a free port, return (server, port)."""
    configure(**kw)
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", port), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=6000)
    ap.add_argument("--title", default="")
    ap.add_argument("--jpeg")
    ap.add_argument("--sd")
    a = ap.parse_args()
    configure(a.title, open(a.jpeg, "rb").read() if a.jpeg else None, a.sd)
    socketserver.ThreadingTCPServer.allow_reuse_address = True
    with socketserver.ThreadingTCPServer(("127.0.0.1", a.port), Handler) as srv:
        print("mock nx-autodev on 127.0.0.1:%d, SD = %s" % (a.port, State.sd), file=sys.stderr)
        srv.serve_forever()


if __name__ == "__main__":
    main()
