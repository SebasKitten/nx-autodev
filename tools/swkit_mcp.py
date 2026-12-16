#!/usr/bin/env python3
"""MCP server (stdio) that exposes swkit as tools for AI agents. No dependencies beyond Python 3.8+.

  claude mcp add nx-autodev -- python /path/to/tools/swkit_mcp.py
  (other clients: command "python", args ["/path/to/tools/swkit_mcp.py"])

Every tool runs one `swkit` command in a child process and returns its JSON result unchanged (same exit-code rules:
"ok": false plus "exit_code" on failure). `switch_shot` returns the screenshot as an image. Every tool takes an
optional `console` (a name from consoles.json, or several comma-separated) or `host`; set SWITCH_CONSOLE /
SWITCH_HOST in the server's environment for a default. Leases, ALERT files and protected paths work as on the CLI.
"""
import base64
import json
import os
import shlex
import subprocess
import sys
import tempfile

SWKIT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "swkit.py")
PROTOCOL = "2024-11-05"

TARGET = {"console": {"type": "string", "description": "console name(s) from consoles.json, e.g. 'oled' or 'oled,erista'"},
          "host": {"type": "string", "description": "console IP (instead of console)"}}


def S(desc, **props):
    req = [k for k, v in props.items() if v.pop("required", False)]
    return {"description": desc, "schema": {"type": "object", "properties": {**props, **TARGET}, "required": req}}


def s(desc, required=False):
    return {"type": "string", "description": desc, "required": required}


def n(desc, required=False):
    return {"type": "number", "description": desc, "required": required}


def b(desc):
    return {"type": "boolean", "description": desc}


# name -> (spec, argv builder)
TOOLS = {
    "switch_info": (S("Console state: sysmodule version, firmware, battery, temperature, running title, lease."),
                    lambda a: ["info"]),
    "switch_doctor": (S("Pass/fail report of everything that breaks unattended use, each problem with a fix.",
                        no_net=b("skip the console -> PC connection test")),
                      lambda a: ["doctor"] + (["--no-net"] if a.get("no_net") else [])),
    "switch_screen": (S("Classify the current screen: home(+tile) | hbmenu | dialog | error | start | lock3 | picker | dark | other."),
                      lambda a: ["screen"]),
    "switch_shot": (S("Screenshot of the console (1280x720 JPEG), returned as an image."), None),
    "switch_press": (S("Press a button (A B X Y L R ZL ZR PLUS MINUS HOME CAPTURE DUP DDOWN DLEFT DRIGHT LSTICK RSTICK). "
                       "Inputs are not acknowledged: verify with switch_screen / switch_shot.",
                       button=s("button name", True), hold_ms=n("hold time"), times=n("repeat count"),
                       with_held=s("button held during the press, e.g. R")),
                     lambda a: ["press", a["button"]] + (["--hold", str(int(a["hold_ms"]))] if a.get("hold_ms") else [])
                     + (["--times", str(int(a["times"]))] if a.get("times") else [])
                     + (["--with-held", a["with_held"]] if a.get("with_held") else [])),
    "switch_stick": (S("Move a stick for a time, then centre it.", stick=s("LEFT or RIGHT", True), x=n("-32768..32767", True),
                       y=n("-32768..32767", True), ms=n("duration (default 500)")),
                     lambda a: ["stick", a["stick"], str(int(a["x"])), str(int(a["y"])), "--ms", str(int(a.get("ms", 500)))]),
    "switch_touch": (S("Tap the touch screen (1280x720 coordinates).", x=n("x", True), y=n("y", True)),
                     lambda a: ["touch", str(int(a["x"])), str(int(a["y"]))]),
    "switch_wait": (S("Wait for a screen class, a screen change or a hash.", screen=s("screen class to wait for"),
                      change=b("wait for any change"), timeout=n("seconds (default 30)")),
                    lambda a: ["wait"] + (["--screen", a["screen"]] if a.get("screen") else [])
                    + (["--change"] if a.get("change") else []) + ["--timeout", str(a.get("timeout", 30))]),
    "switch_run": (S("Launch an NRO through hbmenu + nxlink, collect its stdout, screenshots, telemetry and crash report "
                     "(symbolized). The main test loop.", nro=s("path to the .nro on the PC", True),
                     args=s("arguments for the app"), timeout=n("seconds (default 120)"), shot_every=n("screenshot every S s"),
                     perf_every=n("telemetry every S s"), elf=s("ELF for symbolizing a crash (default: next to the .nro)"),
                     out=s("run folder (default: state dir)"),
                     clip_on_crash=b("opt-in: keep the last 10 s of screen (5 fps) in memory, save crash_clip.mp4 if the app "
                                     "crashes; costs the app ~0.6 % frame time, so leave it off for performance runs")),
                   lambda a: ["run", "--timeout", str(a.get("timeout", 120))]
                   + (["--shot-every", str(a["shot_every"])] if a.get("shot_every") else [])
                   + (["--perf-every", str(a["perf_every"])] if a.get("perf_every") else [])
                   + (["--elf", a["elf"]] if a.get("elf") else []) + (["--out", a["out"]] if a.get("out") else [])
                   + (["--clip-on-crash"] if a.get("clip_on_crash") else [])
                   + ["--", a["nro"]] + shlex.split(a.get("args") or "")),
    "switch_close": (S("Close the running title (verified close dialog)."), lambda a: ["close"]),
    "switch_launch": (S("Launch the HOME tile into hbmenu (title override), or an installed title by id.",
                        title=s("16-hex title id (optional)")),
                      lambda a: ["launch"] + (["--title", a["title"]] if a.get("title") else [])),
    "switch_led": (S("HOME LED. 'attention' when the user must act on the console (clock / settings changes you must not do); "
                     "'auto' afterwards (transfer / command / game-running states).",
                     state=s("auto | attention | off | on | slow | fast | triple | game", True)),
                   lambda a: ["led", a["state"]]),
    "switch_wake": (S("Wake a dark console; unlock passes Start / Screen Lock.", unlock=b("also unlock")),
                    lambda a: ["wake"] + (["--unlock"] if a.get("unlock") else [])),
    "switch_perf": (S("Telemetry samples: clocks, temperatures, battery current. No capture, no measurable overhead.",
                      every=n("seconds between samples (default 1)"), duration=n("seconds (default 10)")),
                    lambda a: ["perf", "--every", str(a.get("every", 1)), "--duration", str(a.get("duration", 10))]),
    "switch_ls": (S("List an SD folder (relative to sdmc:/).", path=s("folder")), lambda a: ["ls"] + ([a["path"]] if a.get("path") else [])),
    "switch_get": (S("Download an SD file or a whole folder to the PC.", remote=s("SD path", True), local=s("PC path", True)),
                   lambda a: ["get", a["remote"], a["local"]]),
    "switch_put": (S("Upload a PC file to the SD card (atomic).", local=s("PC path", True), remote=s("SD path (folder ending in / keeps the name)", True)),
                   lambda a: ["put", a["local"], a["remote"]]),
    "switch_sync": (S("Upload only the changed files of a PC folder to an SD folder.", local=s("PC folder", True),
                      remote=s("SD folder", True), delete=b("also delete SD files that are not in the PC folder"), dry=b("only report")),
                    lambda a: ["sync", a["local"], a["remote"]] + (["--delete"] if a.get("delete") else []) + (["--dry"] if a.get("dry") else [])),
    "switch_rm": (S("Delete an SD file or an empty folder.", remote=s("SD path", True)), lambda a: ["rm", a["remote"]]),
    "switch_tail": (S("Last lines of an SD text file (an app's log).", remote=s("SD path", True), lines=n("line count (default 20)")),
                    lambda a: ["tail", a["remote"], "-n", str(int(a.get("lines", 20)))]),
    "switch_crashes": (S("List Atmosphere crash reports, optionally download them.", fetch=s("PC folder to download into")),
                       lambda a: ["crashes"] + (["--fetch", a["fetch"]] if a.get("fetch") else [])),
    "switch_clip": (S("Record the screen into an MP4 (~30 fps; ~2 % frame-time cost for the running app).", output=s("PC path of the .mp4", True), seconds=n("default 10"),
                      perf=n("also log telemetry every S s (CSV + subtitle track)"),
                      audio=b("also record the console audio (nx-autodev 0.8.0, title must allow video capture)")),
                    lambda a: ["clip", a["output"], "--seconds", str(a.get("seconds", 10))]
                    + (["--perf", str(a["perf"])] if a.get("perf") else []) + (["--audio"] if a.get("audio") else [])),
    "switch_audio": (S("Record what the console plays (running title's final mix, grc:d) into a WAV, 48 kHz s16 stereo. "
                       "Needs nx-autodev 0.8.0 and a title whose NACP allows video capture.",
                       output=s("PC path of the .wav", True), seconds=n("1-600, default 10")),
                     lambda a: ["audio", a["output"], "--seconds", str(a.get("seconds", 10))]),
    "switch_diff": (S("Compare the live screen with a reference PNG saved by `swkit grid ref.png` (160x90 grid).",
                      reference=s("PC path of the reference PNG", True),
                      mask=s("areas to ignore, 'x0,y0,x1,y1;...' in 1280x720 pixels"), heatmap=s("PC path for a diff PNG")),
                    lambda a: ["diff", a["reference"]] + [x for m in (a.get("mask") or "").split(";") if m.strip()
                                                         for x in ("--mask", m.strip())]
                    + (["--heatmap", a["heatmap"]] if a.get("heatmap") else [])),
    "switch_macro": (S("Play a macro file (press / stick / touch / wait / screen steps).", file=s("PC path", True)),
                     lambda a: ["macro", "play", a["file"]]),
    "switch_reboot": (S("Reboot the console back to HOME (verified). Always call with dry=true first and check the plan.",
                        dry=b("plan only (no reboot)")),
                      lambda a: ["reboot"] + (["--dry"] if a.get("dry") else [])),
    "switch_lease": (S("Show, take or release this agent's lease on a console.", action=s("show | take | release", True),
                       tag=s("lease tag (take)"), minutes=n("lease length (take)")),
                     lambda a: ["lease", a["action"]] + (["--tag", a["tag"]] if a.get("tag") else [])
                     + (["--minutes", str(int(a["minutes"]))] if a.get("minutes") else [])),
    "switch_do": (S("Run a step file (one swkit command per line, plus set / sleep / retry / try / expect / save / keep / "
                    "on-fail) and get one short result. Write a step file for anything you do more than once: one call "
                    "instead of one per step. Check it with dry=true first.",
                    file=s("PC path of the step file", True), vars=s("variables, 'NAME=VALUE;NAME=VALUE'"),
                    out=s("folder for ${out}"), dry=b("check every step, touch nothing"), trace=b("one short line per step"),
                    timeout=n("seconds before the server gives up (default 900)")),
                  lambda a: ["--brief", "do", a["file"]] + [x for kv in (a.get("vars") or "").split(";") if kv.strip()
                                                            for x in ("--var", kv.strip())]
                  + (["--out", a["out"]] if a.get("out") else []) + (["--dry"] if a.get("dry") else [])
                  + (["--trace"] if a.get("trace") else [])),
    "switch_cli": (S("Any other swkit command, as an argument list (see `swkit --help`). --force / --ignore-lease / --token "
                     "are refused unless the user set SWKIT_MCP_ALLOW_FORCE=1.",
                     argv={"type": "array", "items": {"type": "string"}, "description": "e.g. [\"sysinfo\"]", "required": True}),
                   lambda a: list(a["argv"])),
}


GUARDED = ("--force", "--ignore-lease", "--token")


def swkit(argv, a, timeout=None):
    if timeout is None:   # 0.6.3: never hang the server: the tool's own timeout + margin, else 15 min
        try:
            timeout = float(a.get("timeout") or a.get("seconds") or a.get("duration") or 0) + 120 or None
        except (TypeError, ValueError):
            timeout = None
        timeout = timeout if timeout and timeout > 120 else 900
    pre = []
    if a.get("console"):
        pre = ["--console", a["console"]]
    elif a.get("host"):
        pre = ["--host", a["host"]]
    try:
        p = subprocess.run([sys.executable, SWKIT] + pre + argv, capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL)   # children never read the JSON-RPC stdin
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"swkit did not finish within {int(timeout)} s"}, "", 4
    out = p.stdout.strip().splitlines()
    try:
        res = json.loads(out[-1])
    except (ValueError, IndexError):
        res = {"ok": False, "error": (p.stderr or p.stdout).strip()[-800:]}
    if p.returncode:
        res["exit_code"] = p.returncode
    extra = "\n".join(out[:-1])   # tail --follow / run print text before the JSON line
    return res, extra, p.returncode


def call(name, a):
    if name == "switch_shot":
        fd, path = tempfile.mkstemp(suffix=".jpg")
        os.close(fd)
        try:
            res, _, rc = swkit(["shot", path], a, timeout=60)
            if rc:
                return [{"type": "text", "text": json.dumps(res)}], True
            data = base64.b64encode(open(path, "rb").read()).decode()
            return [{"type": "image", "data": data, "mimeType": "image/jpeg"}, {"type": "text", "text": json.dumps(res)}], False
        finally:
            os.remove(path)
    spec, build = TOOLS[name]
    argv = build(a)
    if name == "switch_cli" and os.environ.get("SWKIT_MCP_ALLOW_FORCE") != "1" and \
            any(x == g or x.startswith(g + "=") for x in argv for g in GUARDED):
        return [{"type": "text", "text": json.dumps({"ok": False, "error": "switch_cli refuses --force / --ignore-lease / --token; "
                 "ask the user, who can run the command themselves or set SWKIT_MCP_ALLOW_FORCE=1"})}], True
    if name == "switch_do" and os.environ.get("SWKIT_MCP_ALLOW_FORCE") != "1":   # same guard for steps inside the file
        try:
            words = open(a["file"], encoding="utf-8-sig").read().split()
        except OSError as e:
            words, _err = [], e
        if any(w == g or w.startswith(g + "=") for w in words for g in GUARDED):
            return [{"type": "text", "text": json.dumps({"ok": False, "error": "switch_do refuses step files with --force / "
                     "--ignore-lease / --token; ask the user, who can run `swkit do` themselves or set SWKIT_MCP_ALLOW_FORCE=1"})}], True
    res, extra, rc = swkit(argv, a)
    content = [{"type": "text", "text": json.dumps(res)}]
    if extra:
        content.insert(0, {"type": "text", "text": extra[-20000:]})
    return content, bool(rc)


def handle(msg):
    m, mid = msg.get("method"), msg.get("id")
    if m == "initialize":
        return {"protocolVersion": PROTOCOL, "capabilities": {"tools": {}},
                "serverInfo": {"name": "nx-autodev", "version": "0.8.0"}}
    if m == "tools/list":
        return {"tools": [{"name": k, "description": v[0]["description"], "inputSchema": v[0]["schema"]} for k, v in TOOLS.items()]}
    if m == "tools/call":
        name, a = msg["params"]["name"], msg["params"].get("arguments") or {}
        if name not in TOOLS:
            raise KeyError(f"unknown tool {name}")
        content, err = call(name, a)
        return {"content": content, "isError": err}
    if m == "ping":
        return {}
    if mid is None:
        return None   # notification (e.g. notifications/initialized)
    raise KeyError(f"method not found: {m}")


def main():
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        mid = msg.get("id")
        try:
            res = handle(msg)
            if mid is None:
                continue
            reply = {"jsonrpc": "2.0", "id": mid, "result": res}
        except Exception as e:   # noqa: BLE001 - every failure becomes a JSON-RPC error, the server keeps running
            if mid is None:
                continue
            reply = {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601 if isinstance(e, KeyError) else -32603, "message": str(e)}}
        sys.stdout.write(json.dumps(reply) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
