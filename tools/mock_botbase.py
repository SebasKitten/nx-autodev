#!/usr/bin/env python3
"""Tiny fake sys-botbase for offline tests of scripts and agents (no console needed).

  python mock_botbase.py [--port 6000] [--title 0100000000001000]

Answers getVersion (2.5), getTitleID, pixelPeek (a minimal JPEG), rebootCaps (uptime), pixelDiag and
`rebootTo ... dry`; accepts click / press / release / setStick / touch / touchDraw / detachController
silently, like the real sysmodule. Every received line is echoed to stderr.
"""
import argparse
import socketserver
import sys
import threading
import time

# 1x1 white baseline JPEG
JPEG = bytes.fromhex(
    "ffd8ffe000104a46494600010100000100010000ffdb004300080606070605080707070909080a0c140d0c0b0b0c1912130f141d1a1f1e1d1a1c1c"
    "20242e2720222c231c1c2837292c30313434341f27393d38323c2e333432ffc0000b080001000101011100ffc4001f00000105010101010101000000"
    "00000000000102030405060708090a0bffc400b5100002010303020403050504040000017d01020300041105122131410613516107227114328191a1"
    "082342b1c11552d1f02433627282090a161718191a25262728292a3435363738393a434445464748494a535455565758595a636465666768696a7374"
    "75767778797a838485868788898a92939495969798999aa2a3a4a5a6a7a8a9aab2b3b4b5b6b7b8b9bac2c3c4c5c6c7c8c9cad2d3d4d5d6d7d8d9dae1"
    "e2e3e4e5e6e7e8e9eaf1f2f3f4f5f6f7f8f9faffda0008010100003f00fbfcffd9")
T0 = time.time()


class Handler(socketserver.StreamRequestHandler):
    title = ""

    def handle(self):
        pending = []
        for raw in self.rfile:
            line = raw.decode("ascii", "replace").strip()
            print("mock <-", repr(line), file=sys.stderr)
            if line == "":  # flush fence: write buffered replies
                for p in pending:
                    self.wfile.write(p if isinstance(p, bytes) else p.encode("ascii") + b"\n")
                pending.clear()
                continue
            parts = line.split()
            cmd = parts[0]
            if cmd == "pixelPeekBin":
                pending.append(b"JPG %d\n" % len(JPEG) + JPEG)
            elif cmd == "rawProbe":
                pending.append("rawProbe open_rc=0x0 read_rc=0x0 close_rc=0x0 size=3686400 (mock)")
            elif cmd == "pixelAt":
                pending.append(" ".join(["FFFFFF"] * ((len(parts) - 1) // 2)))
            elif cmd == "screenGrid":
                w, h = (int(parts[1]), int(parts[2])) if len(parts) > 2 else (64, 36)
                pending.append(b"GRID %d %d\n" % (w, h) + b"\x80" * (w * h * 3))
            elif cmd == "getVersion":
                pending.append("2.5")
            elif cmd == "getTitleID":
                pending.append(self.title or "0000000000000000")
            elif cmd == "pixelPeek":
                pending.append(JPEG.hex())
            elif cmd == "rebootCaps":
                pending.append("rebootTo 1 <entry> <list> [dry] [nounlock] [payload] [kipmatch=s] [hw=s] uptime=%d" % int(time.time() - T0 + 600))
            elif cmd == "pixelDiag":
                pending.append("pixelDiag reserved=1 calls=0 (mock)")
            elif cmd == "rebootTo":
                if "dry" in parts:
                    pending.append("[reboot] GUARD ok (mock)")
                    pending.append("[reboot] dry: not rebooting")
                else:
                    pending.append("[reboot] no reboot (mock refuses real reboots)")
            # input commands: no reply, like the real sysmodule


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=6000)
    ap.add_argument("--title", default="")
    a = ap.parse_args()
    Handler.title = a.title
    socketserver.ThreadingTCPServer.allow_reuse_address = True
    with socketserver.ThreadingTCPServer(("127.0.0.1", a.port), Handler) as srv:
        print("mock sys-botbase on 127.0.0.1:%d" % a.port, file=sys.stderr)
        srv.serve_forever()


def start_in_thread(port=0, title=""):
    """For tests: start on a free port, return (server, port)."""
    Handler.title = title
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", port), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


if __name__ == "__main__":
    main()
