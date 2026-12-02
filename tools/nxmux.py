#!/usr/bin/env python3
"""nxmux - one PC-wide nxlink stdio listener for several consoles and sessions.

libnx's nxlinkStdio() always connects back to TCP 28771 on the PC that sent the NRO, so only one `nxlink -s`
server per PC can receive app output. With two consoles (one agent session each) the second server cannot bind and
the output is lost or lands in the wrong log. nxmux owns 28771 once and routes each console's stream by its source
IP to the log file that console's current run registered.

Registration (done by `swkit run`): write <dir>/<console_ip>.target containing the absolute log path, then upload
with `nxlink -s` (the upload needs -s; nxlink's own server then fails to bind, which is expected). On connect from
that IP the stream is appended to that path; on disconnect nxmux writes <dir>/<console_ip>.closed (same path as
content). A newer connection from the same IP replaces the older one. Unregistered streams go to <ip>.unregistered.txt.

Control (loopback only, first line of a connection): "NXMUX?" -> "NXMUX 1 pid=<pid>"; "NXMUX STOP" -> exits;
"NXMUX STOPIDLE" -> exits only when no console stream is open and no run is registered (*.target): "STOPPING" | "BUSY".

Run: python nxmux.py --dir DIR [--port 28771] [--idle-exit 3600]. Exits 2 at once if the port is already bound.
swkit starts it by itself; it exits after --idle-exit seconds without a console connection.
Python 3.8+, standard library only.
"""
import argparse
import os
import socket
import sys
import threading
import time

PORT = 28771
LOOPBACK = ("127.0.0.1", "::1")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--idle-exit", type=int, default=3600, help="exit after this many s without a console stream (0 = never)")
    a = ap.parse_args(argv)
    os.makedirs(a.dir, exist_ok=True)
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):    # Windows: no second listener may share the port
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    else:                                         # POSIX: rebind despite TIME_WAIT leftovers (never shares a listening port)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        srv.bind(("0.0.0.0", a.port))
    except OSError as e:
        print("nxmux: port %d busy (%s)" % (a.port, e), flush=True)
        return 2
    srv.listen(8)
    srv.settimeout(1.0)
    logf = open(os.path.join(a.dir, "mux.log"), "a", encoding="utf-8")
    lock = threading.Lock()

    def mlog(msg):
        with lock:
            logf.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
            logf.flush()

    mlog("listening on %d (pid %d)" % (a.port, os.getpid()))
    active = {}           # ip -> socket
    last = [time.time()]
    stop = threading.Event()

    def target_for(ip):
        p = os.path.join(a.dir, ip + ".target")
        for _ in range(50):              # the target is written before the upload; allow 10 s anyway
            try:
                with open(p, encoding="utf-8-sig") as f:
                    t = f.read().strip()
                if t:
                    return t
            except OSError:
                pass
            time.sleep(0.2)
        return os.path.join(a.dir, ip + ".unregistered.txt")

    def open_append(path):
        for _ in range(100):             # the file may be briefly held by the registering process
            try:
                return open(path, "ab", buffering=0)
            except PermissionError:
                time.sleep(0.1)
        return open(path + ".mux.txt", "ab", buffering=0)

    def serve(conn, ip, first):
        with lock:
            old = active.get(ip)
            active[ip] = conn
        try:
            os.remove(os.path.join(a.dir, ip + ".closed"))
        except OSError:
            pass
        if old is not None:
            mlog("%s new connection replaces the old one" % ip)
            try:
                old.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        path = target_for(ip)
        mlog("%s connected -> %s" % (ip, path))
        n = 0
        cap = None
        if path.endswith(".unregistered.txt"):   # 0.6.3: output nobody asked for is capped (1 MiB per stream, file rotated at 4 MiB)
            cap = 1 << 20
            try:
                if os.path.getsize(path) > 4 << 20:
                    os.replace(path, path + ".old")
            except OSError:
                pass
        try:
            conn.settimeout(None)
            with open_append(path) as out:
                if first:
                    out.write(first)
                    n += len(first)
                while True:
                    b = conn.recv(65536)
                    if not b:
                        break
                    out.write(b)
                    n += len(b)
                    if cap is not None and n >= cap:
                        mlog("%s unregistered stream over %d bytes: closed" % (ip, cap))
                        break
        except OSError as e:
            mlog("%s error %s" % (ip, e))
        finally:
            try:
                conn.close()
            except OSError:
                pass
            with lock:
                mine = active.get(ip) is conn
                if mine:
                    del active[ip]
            if mine:
                try:
                    with open(os.path.join(a.dir, ip + ".closed"), "w", encoding="utf-8") as f:
                        f.write(path)
                except OSError:
                    pass
            last[0] = time.time()
            mlog("%s closed (%d bytes) -> %s" % (ip, n, path))

    def handle(conn, ip):
        first = b""
        if ip in LOOPBACK:               # control request or a local test stream
            try:
                conn.settimeout(1.0)
                first = conn.recv(64)
            except OSError:
                first = b""
            if first.startswith(b"NXMUX?"):
                try:
                    conn.sendall(b"NXMUX 1 pid=%d\n" % os.getpid())
                finally:
                    conn.close()
                return
            if first.startswith(b"NXMUX STOPIDLE"):   # 0.6.3: sent by swkit after a run that started this mux
                with lock:
                    busy = bool(active)
                busy = busy or any(f.endswith(".target") for f in os.listdir(a.dir))
                try:
                    conn.sendall(b"BUSY\n" if busy else b"STOPPING\n")
                finally:
                    conn.close()
                if not busy:
                    mlog("stop requested (idle, last run done)")
                    stop.set()
                return
            if first.startswith(b"NXMUX STOP"):
                mlog("stop requested")
                conn.close()
                stop.set()
                return
        last[0] = time.time()
        serve(conn, ip, first)

    while not stop.is_set():
        try:
            conn, addr = srv.accept()
        except socket.timeout:
            with lock:
                idle = not active
            if a.idle_exit and idle and time.time() - last[0] > a.idle_exit:
                mlog("idle exit")
                break
            continue
        except OSError as e:
            mlog("accept error %s" % e)
            time.sleep(0.5)
            continue
        threading.Thread(target=handle, args=(conn, addr[0]), daemon=True).start()
    srv.close()
    mlog("exit")
    return 0


if __name__ == "__main__":
    sys.exit(main())
