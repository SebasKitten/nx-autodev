#!/usr/bin/env python3
"""nxmux - one PC-wide nxlink stdio listener for several consoles and sessions.

libnx's nxlinkStdio() always connects back to TCP 28771 on the PC that sent the NRO, so only one `nxlink -s`
server per PC can receive app output. With two consoles (one agent session each) the second server cannot bind and
the output is lost or lands in the wrong log. nxmux owns 28771 once and routes each console's stream by its source
IP to the log file that console's current run registered.

Registration (any launcher; `swkit run` / `swkit mux register` do the same):
  <dir>/<console_ip>.target  the absolute log path (UTF-8, a BOM is fine). Written before the upload, which uses
                             `nxlink -s` (the upload needs -s; nxlink's own server then fails to bind, as expected).
  <dir>/<console_ip>.lease   optional: expiry as Unix time in seconds (e.g. "1764640000.0"). Rewrite it to refresh.
On connect from that IP the stream is appended to the .target path; on disconnect nxmux writes <dir>/<console_ip>.closed
(same path as content). A newer connection from the same IP replaces the older one. Unregistered streams go to
<ip>.unregistered.txt (capped). Unregister = delete both files.

Lifetime: with --auto-stop GRACE the mux exits by itself once, for GRACE seconds, no console stream was open and no
registration was live. Live = .lease not expired; a .target without .lease counts for --legacy-ttl s (default 900)
after it was last written. So a crashed launcher holds the mux at most until its lease expires. The reason (which
registrations expired) goes to stdout and mux.log. Without --auto-stop it exits after --idle-exit s without a console
stream (0 = never).

Control (loopback only, first line of a connection):
  "NXMUX?"         -> "NXMUX 1 pid=<pid> auto_stop=<s> idle_exit=<s> dir=<absolute dir>"
  "NXMUX STOP"     -> exits
  "NXMUX STAY [S]" -> stay-up mode from now on: auto-stop off, idle exit S s (default 0 = never) -> "OK"
  "NXMUX STOPIDLE" -> exits only when no stream is open and no registration is live: "STOPPING" | "BUSY"

Run: python nxmux.py --dir DIR [--port 28771] [--idle-exit 3600] [--auto-stop GRACE] [--legacy-ttl 900].
Exits 2 at once if the port is already bound. Python 3.8+, standard library only.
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
    ap.add_argument("--idle-exit", type=float, default=3600, help="exit after this many s without a console stream (0 = never)")
    ap.add_argument("--auto-stop", type=float, default=0, help="exit after GRACE s without a stream or a live registration (0 = off)")
    ap.add_argument("--legacy-ttl", type=float, default=900, help="a .target without .lease counts as live this long after its last write")
    a = ap.parse_args(argv)
    a.dir = os.path.abspath(a.dir)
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

    mlog("listening on %d (pid %d) dir=%s auto_stop=%g idle_exit=%g" % (a.port, os.getpid(), a.dir, a.auto_stop, a.idle_exit))
    active = {}           # ip -> socket
    last = [time.time()]
    stop = threading.Event()

    def registrations():
        """-> (live, expired): lists of "ip (reason)" for every <ip>.target in the folder."""
        live, expired, now = [], [], time.time()
        try:
            names = os.listdir(a.dir)
        except OSError:
            return live, expired
        for n in names:
            if not n.endswith(".target"):
                continue
            ip = n[:-len(".target")]
            lease = os.path.join(a.dir, ip + ".lease")
            try:
                with open(lease, encoding="utf-8-sig") as f:
                    exp = float(f.read().strip() or 0)
                (live if now < exp else expired).append("%s (lease %s)" % (ip, "%ds left" % (exp - now) if now < exp
                                                                            else "expired %ds ago" % (now - exp)))
                continue
            except (OSError, ValueError):
                pass
            try:
                age = now - os.path.getmtime(os.path.join(a.dir, n))
            except OSError:
                continue
            (live if age < a.legacy_ttl else expired).append("%s (no lease, written %ds ago)" % (ip, age))
        return live, expired

    def say(msg):   # stdout + mux.log
        mlog(msg)
        try:
            print("nxmux: " + msg, flush=True)
        except (OSError, ValueError):
            pass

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
                    conn.sendall(("NXMUX 1 pid=%d auto_stop=%g idle_exit=%g dir=%s\n"
                                  % (os.getpid(), a.auto_stop, a.idle_exit, a.dir)).encode("utf-8"))
                finally:
                    conn.close()
                return
            if first.startswith(b"NXMUX STAY"):
                parts = first.split()
                try:
                    a.idle_exit = float(parts[2]) if len(parts) > 2 else 0.0
                except ValueError:
                    a.idle_exit = 0.0
                a.auto_stop = 0.0
                say("stay-up mode: auto-stop off, idle_exit=%g" % a.idle_exit)
                try:
                    conn.sendall(b"OK\n")
                finally:
                    conn.close()
                return
            if first.startswith(b"NXMUX STOPIDLE"):
                with lock:
                    busy = bool(active)
                busy = busy or bool(registrations()[0])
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

    quiet = [None]   # since when nothing kept an auto-stop mux alive
    while not stop.is_set():
        try:
            conn, addr = srv.accept()
        except socket.timeout:
            with lock:
                idle = not active
            if a.auto_stop:
                live, expired = registrations() if idle else ([], [])
                if not idle or live:
                    quiet[0] = None
                    continue
                if quiet[0] is None:
                    quiet[0] = max(time.time(), last[0])
                if time.time() - quiet[0] >= a.auto_stop:
                    say("auto-stop: no console stream and no live registration for %gs; %s"
                        % (a.auto_stop, ("expired: " + ", ".join(expired)) if expired else "no registrations left"))
                    break
                continue
            if a.idle_exit and idle and time.time() - last[0] > a.idle_exit:
                say("idle exit after %gs without a console stream" % a.idle_exit)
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
