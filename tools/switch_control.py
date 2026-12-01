#!/usr/bin/env python3
"""Allowlisted sys-botbase 2.5 client: info, screenshot, buttons, sticks, touch.

Host: --host, else the SWITCH_HOST environment variable. Port 6000 (sys-botbase default).
Every action prints one JSON object on stdout; exit 0 = ok, 1 = error, 130 = interrupted.
With --log FILE every action is also appended to a JSONL audit log.

Protocol notes:
- Requests end with CRLF; replies end with LF (CRLF is accepted too).
- Input commands have no HID acknowledgement. A `getVersion` after a command only proves that
  sys-botbase processed it, not that the game saw it. Verify with a screenshot.
- sys-botbase flushes stdout before it parses the next line, so every query is followed by an
  empty line (a no-op "flush fence"), otherwise a reply can stay buffered.
- Hold-type actions always try to release / re-centre, retried once on a fresh connection.
- No memory peek/poke, no raw-command passthrough: only the commands below can be sent.

Python 3.8+, standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import socket
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

MAX_SCREENSHOT_ENCODED = 8 * 1024 * 1024
BUTTONS = frozenset("A B X Y L R ZL ZR PLUS MINUS LSTICK RSTICK DUP DDOWN DLEFT DRIGHT HOME CAPTURE".split())


class ProtocolError(RuntimeError):
    pass


def _integer(value, lower, upper, name):
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError(f"{name} must be an integer in {lower}..{upper}")
    return value


def _button(value):
    if not isinstance(value, str) or value.upper() not in BUTTONS:
        raise ValueError("unknown button")
    return value.upper()


def _allowed_command(command):
    if command in ("", "getVersion", "getTitleID", "pixelPeek", "detachController"):
        return True
    parts = command.split(" ")
    if len(parts) == 2 and parts[0] in ("click", "press", "release"):
        return parts[1] in BUTTONS
    if len(parts) == 4 and parts[0] == "setStick" and parts[1] in ("LEFT", "RIGHT"):
        return all(re.fullmatch(r"-?\d+", x) and -32768 <= int(x) <= 32767 for x in parts[2:])
    if len(parts) == 3 and parts[0] == "touch":
        return all(re.fullmatch(r"\d+", x) for x in parts[1:]) and int(parts[1]) < 1280 and int(parts[2]) < 720
    if len(parts) >= 5 and len(parts) % 2 == 1 and parts[0] == "touchDraw":
        return (all(re.fullmatch(r"\d+", x) for x in parts[1:])
                and all(int(v) < (1280 if i % 2 == 0 else 720) for i, v in enumerate(parts[1:])))
    return False


class _Wire:
    def __init__(self, host, port, timeout):
        self.timeout = timeout
        self.socket = socket.create_connection((host, port), timeout=timeout)
        self.buffer = bytearray()

    def close(self):
        self.socket.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def send(self, command):
        if not _allowed_command(command):
            raise ValueError("command is outside the protocol allowlist")
        self.socket.settimeout(self.timeout)
        self.socket.sendall(command.encode("ascii") + b"\r\n")

    def line(self, maximum):
        deadline = time.monotonic() + self.timeout
        while True:
            end = self.buffer.find(b"\n")
            if end >= 0:
                result = bytes(self.buffer[:end])
                del self.buffer[:end + 1]
                if result.endswith(b"\r"):
                    result = result[:-1]
                if len(result) > maximum or b"\r" in result or b"\x00" in result:
                    raise ProtocolError("invalid or oversized response frame")
                return result
            if len(self.buffer) > maximum + 1:
                raise ProtocolError("response exceeds byte limit")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("response deadline exceeded")
            self.socket.settimeout(remaining)
            part = self.socket.recv(min(65536, maximum + 2 - len(self.buffer)))
            if not part:
                raise ProtocolError("connection closed before response newline")
            self.buffer.extend(part)

    def query(self, command, maximum=128):
        self.send(command)
        self.send("")  # flush fence, see module docstring
        return self.line(maximum)


class SwitchControl:
    def __init__(self, host, log_path=None, *, port=6000, timeout=10.0, dry_run=False, sleeper=time.sleep):
        if not isinstance(host, str) or not host.strip():
            raise ValueError("no host: pass --host or set SWITCH_HOST")
        _integer(port, 1, 65535, "port")
        if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or not .05 <= timeout <= 60:
            raise ValueError("timeout must be finite, in 0.05..60 seconds")
        self.host, self.port, self.timeout = host.strip(), port, float(timeout)
        self.log_path = Path(log_path).resolve() if log_path else None
        self.dry_run = bool(dry_run)
        self.sleep = sleeper
        self.cleanup = None

    def _wire(self):
        return _Wire(self.host, self.port, self.timeout)

    def _log(self, action, params, result):
        if not self.log_path:
            return
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        record = {"timestamp": datetime.now(timezone.utc).isoformat(), "action": action,
                  "host": self.host, "port": self.port, "parameters": params, "result": result}
        with self.log_path.open("a", encoding="utf-8") as output:
            output.write(json.dumps(record, allow_nan=False) + "\n")

    def _perform(self, action, params, plan, operation):
        self.cleanup = None
        self._log(action, params, {"phase": "started", "dry_run": self.dry_run})
        try:
            commands = plan()
            result = ({"ok": True, "dry_run": True, "plan": commands} if self.dry_run else operation())
            result.update(action=action, host=self.host)
            self._log(action, params, result)
            return result
        except BaseException as error:
            self._log(action, params, {"ok": False, "error": str(error) or type(error).__name__,
                                       "cleanup": self.cleanup})
            raise

    @staticmethod
    def _version(wire, compatible=False):
        raw = wire.query("getVersion")
        if not re.fullmatch(rb"\d+\.\d+(?:\.\d+)?", raw):
            raise ProtocolError("invalid getVersion response")
        version = raw.decode("ascii")
        if compatible and version != "2.5":
            raise ProtocolError(f"input commands are pinned to sys-botbase 2.5, received {version}")
        return version

    def info(self):
        def operation():
            with self._wire() as wire:
                version = self._version(wire)
                title = wire.query("getTitleID")
                if title and not re.fullmatch(rb"[0-9A-Fa-f]{16}", title):
                    raise ProtocolError("invalid getTitleID response")
                tid = title.decode("ascii").upper() or None
                if tid == "0000000000000000":
                    tid = None
                return {"ok": True, "version": version, "title_id": tid,
                        "compatible_controls": version == "2.5"}
        return self._perform("info", {}, lambda: ["getVersion", "getTitleID"], operation)

    def screenshot(self, output_path, overwrite=False):
        path = Path(output_path).resolve()

        def operation():
            with self._wire() as wire:
                self._version(wire, True)
                encoded = wire.query("pixelPeek", MAX_SCREENSHOT_ENCODED)
            if not encoded or len(encoded) % 2 or not re.fullmatch(rb"[0-9A-Fa-f]+", encoded):
                hint = ""
                if encoded and not re.fullmatch(rb"[0-9A-Fa-f]+", encoded):
                    hint = " (reply: %r)" % encoded[:160].decode("ascii", "replace")
                raise ProtocolError("pixelPeek returned no JPEG" + hint +
                                    "; a library applet (hbmenu, album) may be in front, see AGENTS.md recovery")
            data = bytes.fromhex(encoded.decode("ascii"))
            if len(data) < 4 or not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
                raise ProtocolError("pixelPeek response fails JPEG SOI/EOI checks")
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("wb" if overwrite else "xb") as output:
                output.write(data)
            return {"ok": True, "artifact": str(path), "bytes": len(data),
                    "sha256": hashlib.sha256(data).hexdigest()}
        return self._perform("screenshot", {"output": str(path)}, lambda: ["getVersion", "pixelPeek"], operation)

    def _restore(self, wire, command):
        def attempt(connection):
            connection.send(command)
            self._version(connection, True)
        try:
            attempt(wire)
            self.cleanup = {"confirmed": True, "reconnected": False}
        except BaseException as first_error:
            wire.close()
            try:
                with self._wire() as fresh:
                    attempt(fresh)
                self.cleanup = {"confirmed": True, "reconnected": True}
            except BaseException as error:
                self.cleanup = {"confirmed": False, "error": str(error)}
                raise ProtocolError("release/neutral delivery unconfirmed; input may still be held") from error
            if not isinstance(first_error, Exception):
                raise first_error

    def _held(self, action, params, validate, activate, restore, duration):
        def plan():
            validate()
            _integer(duration, 1, 10000, "duration_ms")
            return ["getVersion", activate, "getVersion", {"wait_ms": duration}, restore, "getVersion"]

        def operation():
            with self._wire() as wire:
                self._version(wire, True)
                try:
                    wire.send(activate)
                    self._version(wire, True)
                    self.sleep(duration / 1000)
                finally:
                    self._restore(wire, restore)
            return {"ok": True, "requested_duration_ms": duration, "cleanup": self.cleanup}
        return self._perform(action, params, plan, operation)

    def _simple(self, action, params, plan_cmds, validate=lambda: None):
        def plan():
            validate()
            return ["getVersion", *plan_cmds, "getVersion"]

        def operation():
            with self._wire() as wire:
                self._version(wire, True)
                for c in plan_cmds:
                    wire.send(c)
                self._version(wire, True)
            return {"ok": True, "note": "processed by sys-botbase; no HID acknowledgement"}
        return self._perform(action, params, plan, operation)

    def click(self, button):
        value = _button(button)
        # native click presses, waits and releases on the console itself
        return self._simple("click", {"button": value}, [f"click {value}"])

    def hold(self, button, duration_ms):
        value = _button(button)
        return self._held("hold", {"button": value, "duration_ms": duration_ms}, lambda: None,
                          f"press {value}", f"release {value}", duration_ms)

    def hold_click(self, held_button, clicked_button, duration_ms):
        """Hold one button, click another while it is held, then release (e.g. R + A)."""
        held, clicked = _button(held_button), _button(clicked_button)

        def plan():
            if held == clicked:
                raise ValueError("held and clicked buttons must differ")
            _integer(duration_ms, 1, 10000, "duration_ms")
            return ["getVersion", f"press {held}", "getVersion", f"click {clicked}", "getVersion",
                    {"wait_ms": duration_ms}, f"release {held}", "getVersion"]

        def operation():
            with self._wire() as wire:
                self._version(wire, True)
                try:
                    wire.send(f"press {held}")
                    self._version(wire, True)
                    wire.send(f"click {clicked}")
                    self._version(wire, True)
                    self.sleep(duration_ms / 1000)
                finally:
                    self._restore(wire, f"release {held}")
            return {"ok": True, "requested_duration_ms": duration_ms, "cleanup": self.cleanup}
        return self._perform("hold_click", {"held_button": held, "clicked_button": clicked,
                                            "duration_ms": duration_ms}, plan, operation)

    def stick(self, side, x, y, duration_ms):
        value = side.upper() if isinstance(side, str) else ""

        def validate():
            if value not in ("LEFT", "RIGHT"):
                raise ValueError("stick side must be LEFT or RIGHT")
            _integer(x, -32768, 32767, "stick x")
            _integer(y, -32768, 32767, "stick y")
        return self._held("stick", {"side": value, "x": x, "y": y, "duration_ms": duration_ms}, validate,
                          f"setStick {value} {x} {y}", f"setStick {value} 0 0", duration_ms)

    def touch(self, x, y):
        def validate():
            _integer(x, 0, 1279, "touch x")
            _integer(y, 0, 719, "touch y")
        return self._simple("touch", {"x": x, "y": y}, [f"touch {x} {y}"], validate)

    def touch_draw(self, points):
        def validate():
            if len(points) < 4 or len(points) % 2:
                raise ValueError("touchdraw needs x y pairs (>= 2 points)")
            for i, v in enumerate(points):
                _integer(v, 0, 1279 if i % 2 == 0 else 719, "touchdraw coordinate")
        cmd = "touchDraw " + " ".join(str(v) for v in points)
        return self._simple("touchdraw", {"points": points}, [cmd], validate)

    def detach(self):
        """Remove the virtual controller (the next input command re-attaches it)."""
        return self._simple("detach", {}, ["detachController"])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default=os.environ.get("SWITCH_HOST"), help="console IP / hostname (default: $SWITCH_HOST)")
    parser.add_argument("--port", type=int, default=int(os.environ.get("SWITCH_PORT", "6000")))
    parser.add_argument("--log", type=Path, default=os.environ.get("SWITCH_LOG") or None, help="append JSONL audit records (default: $SWITCH_LOG, else none)")
    parser.add_argument("--timeout", type=float, default=10)
    parser.add_argument("--dry-run", action="store_true", help="print the command plan without opening a socket")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("info", help="sys-botbase version + running title id (null = HOME / no game)")
    image = actions.add_parser("screenshot", help="save the current frame as JPEG")
    image.add_argument("--output", required=True, type=Path)
    image.add_argument("--overwrite", action="store_true")
    click = actions.add_parser("click")
    click.add_argument("button", type=str.upper, choices=sorted(BUTTONS))
    hold = actions.add_parser("hold")
    hold.add_argument("button", type=str.upper, choices=sorted(BUTTONS))
    hold.add_argument("--duration-ms", required=True, type=int)
    chord = actions.add_parser("hold-click", help="hold one button while clicking another (e.g. R A)")
    chord.add_argument("held_button", type=str.upper, choices=sorted(BUTTONS))
    chord.add_argument("clicked_button", type=str.upper, choices=sorted(BUTTONS))
    chord.add_argument("--duration-ms", required=True, type=int)
    stick = actions.add_parser("stick")
    stick.add_argument("side", type=str.upper, choices=("LEFT", "RIGHT"))
    stick.add_argument("x", type=int)
    stick.add_argument("y", type=int)
    stick.add_argument("--duration-ms", required=True, type=int)
    touch = actions.add_parser("touch")
    touch.add_argument("x", type=int)
    touch.add_argument("y", type=int)
    tdraw = actions.add_parser("touchdraw")
    tdraw.add_argument("points", type=int, nargs="+")
    actions.add_parser("detach")
    args = parser.parse_args(argv)
    try:
        client = SwitchControl(args.host, args.log, port=args.port, timeout=args.timeout, dry_run=args.dry_run)
        a = args.action
        if a == "info": result = client.info()
        elif a == "screenshot": result = client.screenshot(args.output, args.overwrite)
        elif a == "click": result = client.click(args.button)
        elif a == "hold": result = client.hold(args.button, args.duration_ms)
        elif a == "hold-click": result = client.hold_click(args.held_button, args.clicked_button, args.duration_ms)
        elif a == "stick": result = client.stick(args.side, args.x, args.y, args.duration_ms)
        elif a == "touchdraw": result = client.touch_draw(args.points)
        elif a == "detach": result = client.detach()
        else: result = client.touch(args.x, args.y)
        print(json.dumps(result))
        return 0
    except BaseException as error:
        print(json.dumps({"ok": False, "action": args.action, "error": str(error) or type(error).__name__}))
        return 130 if isinstance(error, KeyboardInterrupt) else 1


if __name__ == "__main__":
    raise SystemExit(main())
