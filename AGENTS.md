# nx-autodev: guide for AI agents

Read this once before sending anything to a console. It covers installing, setting up, the dev loop, the safety rules and recovery. The full command and protocol reference is in [README.md](README.md) ("Technical reference").

## 1. What you are driving

```
PC                                                Switch (Atmosphère + hekate)
swkit.py ───────────────── TCP 6000 ───────────>  nx-autodev sysmodule (always running, core 3)
                                                    input, screenshots + screen recognition, sysinfo,
                                                    telemetry, SD files, reboot, launch, auto-unlock
nxlink -s app.nro ──────── TCP 28280 ──────────>  hbmenu NetLoader (receives + starts the NRO)
nxmux.py (PC-wide) <────── TCP 28771 ───────────  your app's printf (after nxlinkStdio())
```

- **Sysmodule** (`atmosphere/contents/430000000000000B/exefs.nsp`): a background service on the console, so it works on HOME, in hbmenu and inside apps. It is built on sys-botbase 2.5 and keeps its commands.
- **swkit** (`tools/swkit.py`): the only tool you call. Python 3.8+, standard library only, Windows / Linux / macOS. Every call prints **one JSON object**; check `ok` and the exit code.
- **nxmux** (`tools/nxmux.py`): started by `swkit run` when needed. It is the one listener on port 28771 per PC, and routes each console's app output to the run that console belongs to.

Exit codes: 0 ok, 1 error, 2 usage, 3 busy (lease / ALERT), 4 timeout, 5 refused (auth, protected path, unexpected screen), 6 not back after a reboot, 7 never went down, 8 connection lost without uptime reset, 9 unreachable, 10 reboot guard refused, 11 back but not on HOME with the launch tile (ALERT written).

## 2. Install and first-time setup (once per console)

1. Copy the release zip's `atmosphere/` folder to the SD root (it replaces an existing sys-botbase), then reboot. Get the PC tools from the repository (`git clone`, or the release's "Source code" archive): you need `tools/` only.
2. `swkit --host IP info` must show `"kit": true` and `"supported": true`. `kit: false` = stock sys-botbase or another fork: not supported, install the release's `exefs.nsp`. `supported: false` = an older nx-autodev build: `swkit install-sysmodule <exefs.nsp> --reboot`.
3. `swkit --host IP setup` reads the boot setup (hekate entries, NAND, autoboot, reboot payload) and recommends a reboot entry.
   - If the JSON has a `question`, **ask the user** (show the entries), then rerun with `--entry N [--list L]`.
   - Report `warnings` to the user, e.g. a missing reboot payload on an Erista.
   - Never invent a `kipmatch`: set it only when the user wants a kip (e.g. an overclock kip) enforced.
4. `swkit --host IP setup --save NAME` writes `consoles.json`. From then on use `--console NAME`, and never hardcode IPs or tokens in scripts or commits.
5. `swkit --console NAME doctor`: one pass/fail list with a `fix` for every problem. It covers sysmodule version, auto-sleep, Screen Lock, theme, SD space, launches since boot, the reboot plan, lease, nxlink, and whether the console can reach the PC's stdio port. Tell the user about every `fail`; those are things only they can change:
   - Auto-Sleep **Never**: sleep drops Wi-Fi and the console becomes unreachable. If `doctor` reports it, ask the user, then `swkit settings --auto-sleep never` (docked: `--docked-sleep never`). The result shows the old value; it is a console setting, so say what you changed. Or the user sets it: System Settings → Sleep Mode.
   - Charger connected; fixed IP (DHCP reservation).
   - A game whose HOME tile opens hbmenu via title override (R held), on tile 0 or set as `tile`. Any installed application works (a game, a demo, a homebrew forwarder NSP). With no application installed there is no tile, and `run` / `launch` cannot start hbmenu: tell the user.
   - Windows: allow Python inbound on private networks, or app output never arrives.
   - Screen Lock ("press the same button three times") may stay on; the unlock handles it.
6. Optional access token: if a command fails with exit 5 "requires a token", ask the user for it and pass it as `--token`, `SWITCH_TOKEN` or `"token"` in consoles.json.

## 3. The loop: observe → act → verify

Inputs have no acknowledgement. `"ok": true` on an input only means the sysmodule received it; only a later observation proves the effect.

1. `swkit info`: reachable, `alert` false, `lease` free or yours. For anything longer than a single command: `swkit lease take --tag <run>`.
2. `swkit screen`: decide from the class. Use `swkit shot x.jpg` and look at the image when unsure.
3. Act with one input: `press B`, `press A --hold 500`, `stick LEFT 0 32767 --ms 800`, `touch X Y`.
4. Verify with `swkit wait --change`, `wait --screen X [--timeout s]`, or a new `screen` / `shot`.
5. `swkit lease release` when done.

| Screen class | Meaning |
|---|---|
| `home` (+`tile`) | HOME menu; `tile` = selected game tile, or null |
| `hbmenu` | homebrew menu |
| `dialog` | dimmed screen with a box: NetLoader, close prompt, Sleep prompt. Confirm with `screen --settle 2` before acting: a transition frame can look like one |
| `error` | "The software was closed because an error occurred." (crash); A closes it |
| `start` | "Press A" lock screen after boot / wake |
| `lock3` | Screen Lock: "press the same button three times" |
| `picker` | "Who is using the software?" |
| `dark` | black: display off, asleep, loading |
| `other` | an app / game / settings / anything else |

**Console state (0.7.0+).** With a title running, `screen` asks the sysmodule what is in front (`swkit focus`: `app`, `home`, `applet`, `asleep`, `none`) and lets that decide `dialog` vs `other`; the reply has `focus` and `dialog_source` (`state`, or `image` when the console can't tell / runs an older sysmodule), plus `image_screen` when state overrode the picture. `focus=app` means *no system screen covers the title*, not *no dialog on screen*: a dialog the title draws itself (hbmenu's NetLoader box; hbmenu runs under the forwarder title id) still reads `app`, so `wait --screen dialog` stays image-only. The hold-POWER menu is an overlay invisible to both sources: neither sees it.

`home`, `start`, `dialog`, `lock3`, `picker` work in both the Basic White and Basic Black themes. For your own app's screens, record reference hashes once (`swkit hash`) and use `wait --hash H --max-dist N`, or `grid` / `pixel`.

Timing: a command takes ~10 ms, `screen` ~60 ms, `shot` ~65 ms. Poll no faster than you need.

## 4. Hard rules

- **Never press A on HOME without a fresh frame showing the selected tile.** A on HOME launches it. No blind D-pad navigation on HOME.
- Unlock the start screen with **ZR**: any button unlocks it, and ZR does nothing on HOME or in dialogs. Press A only on dialogs you have seen, or inside your own app. Profile picker: `press A --with-held R --hold 2000`.
- Close titles with `swkit close`, which verifies the close dialog. Never press HOME → X → A blind.
- Leases: exit 3 means someone else drives the console. Never `--ignore-lease` or `lease take --force` without the user's OK.
- An ALERT file (exit 3, `alert: true`) means an automatic recovery failed: stop and ask a human. Clear it only when the user says so (`swkit alert --clear`).
- Reboot only after `swkit reboot --dry` showed the right entry and `GUARD ok`. Exit 10 means a guard refused (wrong NAND, stock entry, missing kip, Erista reboot chain): report it. Don't override with `--nand-any` / `--chain-ok` without the user's OK.
- No memory peek/poke: it is disabled unless the user created `config/nx-autodev/allow_memory`, and you must not enable it.
- When the user must do something on the console that you must not (clock / OC changes, console settings, SD deletes, a dialog only they may answer): `swkit led attention`, tell them what to do, then `swkit led auto` once it is done.
- No `--force` writes (system folders, boot files, `config/nx-autodev/`) except a sysmodule update or a setting the user asked for. No `--force` reads of `Nintendo/`, `emummc/`, `backup/` unless asked.
- Deleting: `rm` removes one file or one empty folder, never recursively. `sync --delete` only touches files under its target folder, refuses top-level folders (`switch`, the SD root) and refuses to remove more than half of a folder's files (more than 20); run `--dry` first and never pass `--force` to get past those checks without the user's OK.
- Changing console settings (`swkit settings --auto-sleep ...`): only after the user agreed; report the old value.
- Up to 8 connections per console (0.8.5+). Over the cap the newcomer gets `ERR busy` (swkit retries for `SWKIT_BUSY_WAIT` s, default 20, then exit 3); an active client is never reset. Close a connection on EOF. Don't retry a failing command in a loop: after two failures, change approach or report.
- Pin the kit version per test run: `swkit info --expect-kit X.Y.Z` (exit 5 on a mismatch) before trusting results from a console someone else may have updated.
- Keep evidence: every `swkit run` writes a run folder (stdio log, screenshots, perf.csv, crash report). Report its path.

## 5. Build → deploy → run

1. In your app, call `socketInitializeDefault(); nxlinkStdio();` so `printf` reaches the PC.
2. `swkit run build/app.nro [args] --shot-every 10 --timeout 300`:
   - From hbmenu, or from HOME with the launch tile selected: it starts hbmenu on the console (title override), opens NetLoader (verified) and uploads with `nxlink -s`. Anything else gives exit 5, no blind navigation; `--close` closes a running title first.
   - It writes `stdio.log` and timed screenshots to the run folder. It ends when the app closes its stdio connection or at `--timeout` (`--timeout-ok` for long runs).
   - `--perf-every 1`: CPU / GPU / memory clocks, SoC / PCB temperature, battery current and voltage into `perf.csv`, with min/avg/max in the result. Overhead was measured within run-to-run noise.
   - `--reboot-after 60`: reboots first once the console has 60+ application launches since boot. R+A launches start failing after ~80-180 per boot on HOS 22.x. `swkit resources` shows the system's kernel resources (sessions, events, threads); compare it before and after a batch of launches, and `doctor` warns when one runs low.
   - **Crash:** a new Atmosphère crash report is downloaded and symbolized (with the `.elf` next to the `.nro`, or `--elf`), and the crash dialog is closed. The run then exits 1 with `crash.backtrace`, like `"PC: my_func (source/main.c:35) +0x22c"`. Report the backtrace and don't rerun the same build hoping it passes.
3. Drive the app with `screen`, `press`, `stick`, `touch`, `wait`, or a macro (section 7).
4. The app exits itself, or `swkit close`.

Logs and recordings:
- `swkit tail switch/myapp/log.txt -n 50` reads the end of a log your app writes to the SD card; `-f --duration 60` follows it as it grows (text on stdout, one JSON line at the end). Use it for apps that log to SD instead of `nxlinkStdio()`.
- `swkit get switch/myapp/logs out/` downloads a whole folder.
- `swkit clip out.mp4 --seconds 15` records the screen (~30 fps, ~2 % frame-time cost for the app; `--fps 10` ~1 %). Needs ffmpeg (`$FFMPEG` or PATH), else `--frames-only` keeps the JPEGs. Start it after `run` has launched the app, not during the launch. `--perf 1` adds telemetry: `<out>.perf.csv` plus a subtitle track in the MP4 (clocks, temperatures, battery current per second).
- **Clip on crash (option, off by default):** `swkit run app.nro --clip-on-crash` keeps the last 10 s of screen at 5 fps in PC memory and writes `crash_clip.mp4` (+ frames) to the run folder only when the app crashes; `--clip-always` keeps it after every run. The ring costs the app ~0.6 % frame time at the default 5 fps, measured with `tools/nxbench`; `--clip-fps 2` costs less. Use it when hunting a crash; leave it off for performance measurements or when the user's app needs every cycle.
- `swkit diff ref.png` compares the live screen with a reference saved earlier by `swkit grid ref.png` (160x90 grid): `match`, `changed_pct`, `mean_diff`, `dhash_distance`. `--mask x0,y0,x1,y1` ignores an area (clock, FPS counter; 1280x720 pixels), `--heatmap diff.png` shows what changed, `--fail` exits 1 on a mismatch. Animated areas (hbmenu's wave band, clocks, spinners) count as changes: mask them or raise `--max-changed`. Use it to check that a UI screen or a scene looks as before.

MCP: `tools/swkit_mcp.py` exposes the same commands as tools (`switch_screen`, `switch_shot` returns an image, `switch_run`, ...). If your client has it configured, use those tools; the rules in this file apply the same way. `switch_cli` refuses `--force`, `--ignore-lease` and `--token` unless the user started the server with `SWKIT_MCP_ALLOW_FORCE=1`: ask the user instead of working around it.

Files: `swkit sync build/sd switch/myapp` uploads only changed files (size, then SHA-256 on the console; a per-console manifest skips re-hashing files unchanged since the last sync). `--verify` re-hashes everything, `--delete` removes remote files that are not local. Single files: `swkit put local switch/myapp/`; back with `swkit get REMOTE LOCAL` (streamed to `LOCAL.part`, renamed when complete; any size). Paths may contain spaces. List / delete: `ls`, `rm` (a file, or an empty folder; never recursive). Crash reports outside `run`: `swkit crashes --fetch DIR`, then `swkit symbolize REPORT --elf app.elf`.

Homebrew in application mode gets CPU cores 0-2. Core 3 is shared with the system, including this sysmodule, and can stall for seconds.

**Core-3 starvation (measured, OLED 2026-12-16).** A title that runs heavy work on core 3 (possible with extended core masks) starves the console's Wi-Fi / socket services: kit sends stall 1-2 s, nifm reports 0 bars, audio drops up to 20 % of packets, clips and perf samples stall too. The same title on cores 0-2: 0 drops, sends ≤ 6 ms. For any streaming result (`audio`, `clip`, `perf`) the title must leave core 3 free; if it can't, label the result as affected, don't tune the kit.

### Audio capture (0.8.x)

- `swkit audio out.wav --seconds N` records the running title's final mix (grc:d game-recording feed; PCM s16 stereo 48 kHz). `swkit clip out.mp4 --seconds N --audio` muxes it as AAC.
- Needs a title running with NACP `video_capture` != 0 (offset 0x3035). `swkit grcprobe audio 5` first: `pkts` > 0, `stuck` 0. Since 0.8.10 a blocked grc:d read is abandoned when the capture stops (`abandoned` ≥ 1, `stuck` 0) and the next capture opens a fresh session; after 4 abandons in one boot audio is refused until a reboot. `stuck=1` only happens on older kits (blocked until the title exits). An abandon means the title gave no audio feed: check that it runs, is in front and allows video capture.
- Pre-roll: `--preroll auto[:S]` (default) skips leading silence until the first sound (wait ≤ S s, 20), then keeps N s; `preroll_s` = silence skipped. Titles may be silent or muted on purpose for a while (loading, a muted internal run): trigger on a log line that proves audible output, not on launch.
- Result fields to judge: `ok`, `drop_pct`, `drops`, `peak_dbfs`, `nonzero_pct`, `first_sound_s`, `gaps` ([t_s in the WAV, s dropped]: each drop is a ~21 ms hole spliced out), `send_max_ms`, `wifi_bars_min` (nifm gives bars 0-3 only, no RSSI). All-zero PCM → `ok: false` "digital silence". `<wav>.meta.json` holds the per-second timeline; `--raw` writes the raw stream first to rule out the PC side.
- grc:d `Begin` runs once per boot (a second call aborts grc); the sysmodule tracks it. Don't reload the sysmodule mid-boot to "reset" audio.

### Verdicts

Report a test as **VALID** only when every gate holds; otherwise **INVALID** with the failing field, or **INCONCLUSIVE** when the setup was wrong (wrong kit version, title not running / still loading, muted phase, trigger never fired). Never call an inconclusive run a pass or a fail of the code under test.
- Audio gate (README "Audio capture gate"): kit version OK, `grcprobe audio` pkts > 0 / stuck 0, `audio` ok + `drop_pct` 0 + sound present (`peak_dbfs` > −60 while the title makes sound), `clip --audio` has h264 + aac — with the title off core 3.
- Run gate: `run` exit 0, no crash report, expected log lines in `stdio.log`, screen class as expected afterwards.
- Perf: compare only runs with the same kit version, core mask, clocks and scene; quote min/avg/max from `perf.csv`.

## 6. Several consoles and several agents

- Each console has its own name, lease and ALERT file. One agent session per console works in parallel, and app output is routed per console by nxmux. Don't start your own `nxlink -s` server next to it: it would take port 28771. Own launcher or CI: `swkit --console NAME mux register --log FILE --ttl S`, then plain `nxlink -a IP -s app.nro` (README *External launchers / CI*); `swkit mux status|start|stop` manages the listener.
- One command on several consoles: `swkit --console a,b run app.nro`. It prints one JSON with `codes` and `results` per console, and exits with the worst child code.
- Agents on one PC share leases through `SWITCH_KIT_STATE` (one state folder for all).
- Uploads to several consoles share the Wi-Fi airtime (e.g. 14.5 MB/s alone, 8 + 8 MB/s for two).

## 7. Input macros

```
# comment
screen home 5          wait up to 5 s for a screen class (start every macro with one)
press ZR [ms]          tap, optional hold time
down B / up B          hold / release
stick LEFT 0 32767 [ms]
touch 640 360
wait 0.5
shot frame.jpg
```

- `swkit macro play steps.txt [--speed 2] [--dry]`: every held button and stick is released at the end, also on errors. The same hard rules apply as for single inputs (no A on HOME).
- `swkit macro record steps.txt --duration 30`: records what a **human** does on the console's controllers, in the same format. Quick taps are kept.

## 8. Step files and saving tokens

Every tool call costs tokens for the call and its JSON, and a screenshot costs far more. When you do something a second time, write it down as a step file and run it with one call:

```
# boot_check.txt      run: swkit --console oled --brief do boot_check.txt --var nro=build/app.nro
# (full-line comments only)
on-fail shot ${out}/fail.jpg
screen
expect screen=home
run ${nro} --timeout 120 --out ${out}/run
expect timed_out=false
keep exit log
```

Line by line: `on-fail` registers a screenshot that is taken only if a later step fails (register these first). `expect screen=home` stops the file with exit 5 unless the console is on HOME. `keep` copies fields of the last result into `kept`.

- A step is any swkit command without the leading `swkit` and without global options (`--console`, `--host`, `--brief` go on the `do` line). Not allowed in a step: `do`, `lease`, `setup`, `install-sysmodule`, `tail --follow`.
- Directives:

  | Directive | Meaning |
  |---|---|
  | `set NAME=VALUE` | variable; `--var NAME=VALUE` on the command line wins |
  | `${NAME}` | built in: `${out}` (output folder, created on first use), `${console}`, `${host}`, `${ts}`, `${recipe_dir}` |
  | `sleep S` | pause on the PC |
  | `expect FIELD=VALUE ...` | check the last result; also `!=` `<` `>` `<=` `>=` and `~` (regex); dotted fields (`lease.owner`) |
  | `save NAME=FIELD` | last result's field into `${NAME}` (e.g. `hash`, then `save h=hash`, `wait --hash ${h}`) |
  | `keep FIELD` / `keep NAME=FIELD` | add a field to the final result's `kept` |
  | `retry N COMMAND` | up to N more attempts, 1 s apart |
  | `try COMMAND` | a failure doesn't stop the file (check with `expect ok=false`) |
  | `on-fail COMMAND` | runs when a later step fails, e.g. a screenshot for the human |

- The whole file is checked before anything runs: unknown commands, bad options and refused steps exit 2 and touch nothing. `--dry` only checks (and says whether the file sends input).
- The lease is taken once for the whole file, and only when a step sends input. A file of read-only steps (`screen`, `wait`, `clip`, `shot`, `get`, `tail` ...) runs even while someone else holds the lease.
- Result: `{"ok", "steps", "done", "s", "kept", "files", "failed": {"line", "step", "error", "code", "on_fail"}}`. The exit code is the failed step's code. `--trace` adds one short line per step.
- MCP: `switch_do` (file, vars `"a=1;b=2"`, out, dry, trace). Step files with `--force` / `--ignore-lease` / `--token` are refused there unless the user set `SWKIT_MCP_ALLOW_FORCE=1`.
- Examples: `recipes/`.

Other ways to spend fewer tokens:
- `--brief` (or `SWITCH_BRIEF=1`) on any command: strings over 160 characters are cut, lists of more than 5 values keep the last 3, lists of objects become `"[N items]"`, objects nest 2 levels. Leave it off when you need the full list (`ls`, `crashes`).
- Read the screen as text (`screen`, `wait --screen`, `hash`, `diff`, `pixel`), not as a picture. Use `shot` only when the text answer is not enough, or for the human.
- Read logs with `tail REMOTE -n 20`, not `get`. Read a `run` result's `log_tail`, and open `stdio.log` only when it is not enough.
- Branch on the exit code first and parse the JSON only when you need a value.
- Keep step files in your own project (e.g. `tools/switch/`), not in the kit folder, so updates don't overwrite them.

## 9. Reboot and recovery

| Symptom | Action |
|---|---|
| `dark` (asleep / display off) | `swkit wake` (`--unlock` also passes Start / Screen Lock) |
| `error` (crash dialog) | `swkit wake` or `press A`; `run` already does this |
| `info` ok, `shot` fails ("pixelPeek returned no JPEG") | `swkit recover` |
| many launches since boot, R+A launches hang | `swkit reboot` |
| Atmosphère fatal screen (red text) | not recoverable remotely: human |
| `info` fails / exit 9 that persists | console asleep, off or Wi-Fi down: human |
| `swkit reboot` exit 6 / 7 / 11, or an ALERT | human |

`swkit reboot`:
- It refuses while a title runs (`--allow-title` for hbmenu). It sends the reboot and confirms it by connection loss plus an uptime reset.
- It then waits for HOME with the launch tile. The sysmodule's auto-unlock presses ZR on Start and ZR ×3 on Screen Lock. Typically ~35 s to HOME.
- Entry 0 (default) = plain reboot, the way the console booted.
- Update the sysmodule itself: `swkit install-sysmodule exefs.nsp --reboot` (atomic write + read-back hash, then reboot to HOME).

Health: `swkit sysinfo` (firmware, battery, temperature, heap, launches), `swkit perf --every 1 --duration 60`, `swkit bench` (latency).

## 10. Offline testing

`python tools/mock_autodev.py --port 16000 [--jpeg frame.jpg] [--sd DIR]` emulates the sysmodule. Point swkit at it with `--host 127.0.0.1 --port 16000`. `python -m unittest discover -s tests` runs the suite.

## 11. Session checklist

1. `swkit doctor` (first session on a console) or `swkit info` → `swkit lease take --tag <run>`.
2. `swkit screen`: get to HOME with the launch tile selected (`swkit close` if a title runs, `swkit wake` if dark).
3. `swkit run app.nro --shot-every 10 [--perf-every 1] [--clip-on-crash]` (the clip option only while chasing a crash). Installed titles: `swkit launch --title <id>`; then `screen` / `focus` to confirm it is in front.
   Recording: `clip` / `audio` only after the title is past loading and audible, with core 3 free.
4. Observe / act / verify; read `crash.backtrace` (and watch `crash_clip.mp4`) if it crashed.
5. Many launches or odd behaviour → `swkit reboot`.
6. `swkit lease release`; report the run folder.
