#!/usr/bin/env python3
"""Client for the extra commands of the low-memory sys-botbase build (rebootCaps, rebootTo, pixelDiag).

  sbreboot.py [--host H] caps      exit 0 if `rebootTo` is supported (prints uptime), 1 otherwise
  sbreboot.py [--host H] diag      pixelDiag: capture / heap statistics
  sbreboot.py [--host H] reboot --entry N --list L [--dry] [--nounlock] [--payload] [--kipmatch S] [--hw erista|mariko]

Host: --host, else $SWITCH_HOST. Stock sys-botbase ignores unknown commands, so `caps` is the safe probe.

Reboot exit codes:
  0  reboot confirmed: the command's TCP connection died AND the console came back with a reset uptime
     (or, with --dry, the plan was printed)
  10 refused by the kip guard          5  aborted / failed before rebooting
  6  console did not come back         7  console kept answering (no reboot)
  8  connection died but uptime did not reset (sysmodule crash or network blip, not a reboot)

Python 3.8+, standard library only.
"""
import argparse
import os
import re
import socket
import sys
import time


def talk(host, port, lines, wait, stop=None):
    """Send lines, return reply lines received within `wait` s (stops early when stop(line) is true)."""
    s = socket.create_connection((host, port), timeout=5)
    s.settimeout(0.5)
    for ln in lines:
        s.sendall(ln.encode('ascii') + b'\r\n')
    buf, out, t0 = b'', [], time.time()
    try:
        while time.time() - t0 < wait:
            try:
                c = s.recv(4096)
            except socket.timeout:
                continue
            if not c:
                break
            buf += c
            while b'\n' in buf:
                ln, buf = buf.split(b'\n', 1)
                ln = ln.rstrip(b'\r').decode('ascii', 'replace')
                out.append(ln)
                if stop and stop(ln):
                    return out
    except OSError:
        pass  # console went down mid-reply
    finally:
        s.close()
    return out


def caps_info(host, port, wait=4.0):
    """None if the build has no rebootTo; else {'uptime': seconds since console boot, or None}."""
    try:
        out = talk(host, port, ['rebootCaps', ''], wait, stop=lambda l: l.startswith('rebootTo '))
    except OSError:
        return None
    for l in out:
        if l.startswith('rebootTo 1'):
            m = re.search(r'uptime=(\d+)', l)
            return {'uptime': int(m.group(1)) if m else None}
    return None


def probe_lost(s, cap=120.0):
    """True when the command's own connection is gone (console rebooted or sysmodule died), False if it still answers after `cap` s."""
    t0, silent = time.time(), 0
    while time.time() - t0 < cap:
        try:
            s.settimeout(3.0)
            s.sendall(b'getVersion\r\n\r\n')
            d = s.recv(256)
            if not d:
                return True
            silent = 0
        except socket.timeout:
            silent += 1
            if silent >= 2:
                return True
        except OSError:
            return True
        time.sleep(1.5)
    return False


def reboot(host, port, entry, lst, dry, nounlock, kipmatch, hw, payload=False, cap=120.0, back_wait=240.0):
    cmd = ('rebootTo %d %d' % (entry, lst) + (' dry' if dry else '') + (' nounlock' if nounlock else '')
           + (' payload' if payload else '') + (' kipmatch=' + kipmatch if kipmatch else '') + (' hw=' + hw if hw else ''))

    def done(l):
        return (('GUARD:' in l and 'GUARD ok' not in l) or 'no reboot' in l or 'aborting' in l
                or 'dry:' in l or 'still running' in l or 'rebooting' in l)

    s = socket.create_connection((host, port), timeout=5)
    try:
        s.settimeout(2.0)
        s.sendall(b'getVersion\r\n\r\n')
        try:
            s.recv(256)  # the connection is alive before the command; a reboot is then proven by it dying
        except socket.timeout:
            pass
        out, buf = [], b''
        s.sendall(cmd.encode('ascii') + b'\r\n\r\n')
        t_cmd = time.time()
        s.settimeout(0.5)
        stop = False
        while time.time() - t_cmd < 25.0 and not stop:
            try:
                c = s.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if not c:
                break
            buf += c
            while b'\n' in buf:
                ln, buf = buf.split(b'\n', 1)
                ln = ln.rstrip(b'\r').decode('ascii', 'replace')
                if ln.strip() == '' or re.fullmatch(r'\d+\.\d+', ln.strip()):
                    continue  # getVersion echo
                out.append(ln)
                if done(ln):
                    stop = True
        for ln in out:
            print(ln)
        txt = '\n'.join(out)
        if any('GUARD:' in l and 'GUARD ok' not in l for l in out):
            return 10
        if 'aborting' in txt or 'failed rc=' in txt or 'unreadable' in txt or 'usage:' in txt:
            return 5
        if dry and 'dry:' in txt:
            return 0
        if not probe_lost(s, cap):
            print('[sbreboot] console still answers %d s after the command: no reboot' % int(cap))
            return 7
        print('[sbreboot] connection lost after the command; waiting for the console to check its uptime')
        tb = time.time()
        while time.time() - tb < back_wait:
            ci = caps_info(host, port, wait=3.0)
            if ci is not None:
                elapsed = time.time() - t_cmd
                if ci['uptime'] is None:
                    print('[sbreboot] console back after %d s; build reports no uptime: reboot assumed' % int(elapsed))
                    return 0
                if ci['uptime'] < elapsed + 10:
                    print('[sbreboot] reboot confirmed: uptime %d s < %d s since the command + 10' % (ci['uptime'], int(elapsed)))
                    return 0
                print('[sbreboot] connection died but uptime did NOT reset (uptime %d s, %d s since the command): '
                      'sysmodule crash or network blip, not a reboot' % (ci['uptime'], int(elapsed)))
                return 8
            time.sleep(3)
        print('[sbreboot] console did not answer within %d s after the connection was lost' % int(back_wait))
        return 6
    finally:
        s.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--host', default=os.environ.get('SWITCH_HOST'), help='console IP / hostname (default: $SWITCH_HOST)')
    ap.add_argument('--port', type=int, default=int(os.environ.get('SWITCH_PORT', '6000')))
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('caps')
    sub.add_parser('diag')
    r = sub.add_parser('reboot')
    r.add_argument('--entry', type=int, default=0, help='hekate entry index to boot (0 = plain reboot, Erista)')
    r.add_argument('--list', type=int, default=0, help='0 = hekate_ipl.ini entries, 1 = ini/ folder list')
    r.add_argument('--dry', action='store_true', help='print the plan, do not reboot (always do this first)')
    r.add_argument('--nounlock', action='store_true', help='do not arm the one-shot "Press A" unlock for the next boot')
    r.add_argument('--payload', action='store_true', help='Erista: allow the bpc:ams payload route (known to hang)')
    r.add_argument('--kipmatch', default='', help='kip1= substring the entry must contain (sysmodule default: hoc)')
    r.add_argument('--hw', default='', choices=('', 'erista', 'mariko'), help='override hardware detection')
    a = ap.parse_args(argv)
    if not a.host:
        ap.error('no host: pass --host or set SWITCH_HOST')
    if a.cmd == 'diag':
        out = talk(a.host, a.port, ['pixelDiag', ''], 4.0, stop=lambda l: l.startswith('pixelDiag'))
        out = [l for l in out if l.startswith('pixelDiag')]
        print('\n'.join(out) if out else 'no pixelDiag reply (not the low-memory build)')
        return 0 if out else 1
    if a.cmd == 'caps':
        ci = caps_info(a.host, a.port)
        if ci is None:
            print('rebootTo not supported')
            return 1
        print('rebootTo supported, uptime=%s s' % ci['uptime'])
        return 0
    return reboot(a.host, a.port, a.entry, a.list, a.dry, a.nounlock, a.kipmatch, a.hw, a.payload)


if __name__ == '__main__':
    sys.exit(main())
