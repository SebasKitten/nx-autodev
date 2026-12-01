#!/usr/bin/env python3
"""0.3.0 step-1 probe: measure the experimental screen commands of the sysmodule.

  python probe_screen.py [--host H] --out DIR [--reps 3]

Runs (each --reps times) getVersion, pixelPeek (hex), pixelPeekBin, rawProbe (default chunk and 64 KiB),
pixelAt (fixed points), screenGrid 64 36, and writes:
  DIR/summary.json   timings + raw reply lines
  DIR/peek.jpg       JPEG from pixelPeekBin
  DIR/grid.png       screenGrid result, scaled up (stdlib PNG writer) for a visual check against peek.jpg
Read-only: sends no input. Standard library only.
"""
import argparse
import json
import os
import socket
import statistics
import struct
import sys
import time
import zlib

POINTS = [(20, 300), (40, 500), (600, 300), (640, 30), (640, 360), (640, 700), (1240, 360), (235, 188)]


class Conn:
    def __init__(self, host, port, timeout=20):
        self.s = socket.create_connection((host, port), timeout=timeout)
        self.buf = b""

    def send(self, line):
        self.s.sendall(line.encode("ascii") + b"\r\n\r\n")   # command + flush fence

    def _fill(self):
        d = self.s.recv(1 << 16)
        if not d:
            raise ConnectionError("closed")
        self.buf += d

    def line(self):
        while b"\n" not in self.buf:
            self._fill()
        ln, self.buf = self.buf.split(b"\n", 1)
        return ln.rstrip(b"\r").decode("ascii", "replace")

    def exact(self, n):
        while len(self.buf) < n:
            self._fill()
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def close(self):
        self.s.close()


def timed(fn):
    t = time.perf_counter()
    r = fn()
    return r, (time.perf_counter() - t) * 1000


def png(path, w, h, rgb, scale):
    raw = b""
    for y in range(h * scale):
        row = rgb[(y // scale) * w * 3:(y // scale + 1) * w * 3]
        raw += b"\x00" + b"".join(row[x * 3:x * 3 + 3] * scale for x in range(w))
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w * scale, h * scale, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default=os.environ.get("SWITCH_HOST"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("SWITCH_PORT", "6000")))
    ap.add_argument("--out", required=True)
    ap.add_argument("--reps", type=int, default=3)
    a = ap.parse_args()
    if not a.host:
        ap.error("no host")
    os.makedirs(a.out, exist_ok=True)
    c = Conn(a.host, a.port)
    res = {"host_set": True, "tests": {}}

    def rec(name, ms, reply, extra=None):
        t = res["tests"].setdefault(name, {"ms": [], "replies": []})
        t["ms"].append(round(ms, 1))
        if len(t["replies"]) < 2:
            t["replies"].append(reply)
        if extra:
            t.update(extra)

    for _ in range(a.reps):
        c.send("getVersion"); v, ms = timed(c.line); rec("getVersion", ms, v)
        c.send("pixelPeek"); h, ms = timed(c.line)
        rec("pixelPeek_hex", ms, h[:60], {"jpeg_bytes": len(h) // 2 if not h.startswith("ERR") else 0})

        def peekbin():
            hdr = c.line()
            if not hdr.startswith("JPG "):
                return hdr, b""
            return hdr, c.exact(int(hdr.split()[1]))
        c.send("pixelPeekBin"); (hdr, jpg), ms = timed(peekbin)
        rec("pixelPeekBin", ms, hdr, {"jpeg_ok": jpg[:2] == b"\xff\xd8" and jpg[-2:] == b"\xff\xd9"})
        if jpg:
            open(os.path.join(a.out, "peek.jpg"), "wb").write(jpg)

        for arg in ("rawProbe", "rawProbe chunk=65536"):
            c.send(arg); r, ms = timed(c.line); rec(arg, ms, r)

        cmd = "pixelAt " + " ".join(f"{x} {y}" for x, y in POINTS)
        c.send(cmd); r, ms = timed(c.line); rec("pixelAt", ms, r, {"points": POINTS})

        def grid():
            hdr = c.line()
            if not hdr.startswith("GRID "):
                return hdr, b""
            _, w, hh = hdr.split()
            return hdr, c.exact(int(w) * int(hh) * 3)
        c.send("screenGrid 64 36"); (hdr, g), ms = timed(grid)
        rec("screenGrid_64x36", ms, hdr)
        if g:
            png(os.path.join(a.out, "grid.png"), 64, 36, g, 10)

    c.send("pixelDiag"); res["pixelDiag"] = c.line()
    c.close()
    for t in res["tests"].values():
        t["ms_median"] = statistics.median(t["ms"])
    json.dump(res, open(os.path.join(a.out, "summary.json"), "w"), indent=1)
    for k, t in res["tests"].items():
        print(f"{k:24s} median {t['ms_median']:8.1f} ms  {t['replies'][0][:110]}")
    print(res["pixelDiag"][:200])
    return 0


if __name__ == "__main__":
    sys.exit(main())
