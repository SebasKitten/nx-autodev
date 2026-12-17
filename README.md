# nx-autodev

**Test your homebrew or game port on a real Nintendo Switch without touching the console.** Your PC (or an AI agent) copies the new build over Wi-Fi, starts it, presses the buttons, looks at the screen, collects logs and crash reports, and reboots the console when something goes wrong. You keep coding; the Switch tests itself.

It has two parts:
- a **sysmodule**: a small background service you copy to the Switch's SD card once. It runs everywhere (HOME menu, hbmenu, inside games) and uses very little memory.
- **`swkit`**: a single Python script on your PC (no install, no dependencies) that talks to it. Every command prints one line of JSON, so scripts and AI agents can read the result.

### Why not just sys-botbase?

nx-autodev started as a fork of [sys-botbase](https://github.com/olliz0r/sys-botbase), the well-known remote-control sysmodule. sys-botbase is great for pressing buttons and taking screenshots, but it was built for game bots, not for testing your own builds all day. nx-autodev keeps its commands and adds what an unattended dev loop needs:

- **Stable on current firmware.** Stock sys-botbase 2.5 crashed the system at boot on HOS 22.x next to other sysmodules; nx-autodev runs in a 2 MiB heap.
- **Much faster.** About 2.5 ms per command instead of ~100 ms, screenshots in ~45 ms.
- **It can see.** It knows whether the console shows HOME (and which tile is selected), hbmenu, a dialog, a crash screen or a lock screen, in both themes, and refuses to press buttons when it isn't sure what they would do.
- **Files and apps.** Upload, download and sync files on the SD card (checked by SHA-256), start your NRO and capture its output, fetch crash reports with function names and line numbers.
- **Recovers by itself.** Reboots back to the HOME menu on its own (wakes the screen, passes the lock screen), with guards against booting the wrong NAND or payload, so overnight test runs keep going.
- **Safer.** Optional access token, write-protected system folders, memory editing off by default, and a watchdog so a stuck client can't freeze it.
- **It can hear.** Records what the console plays (the running game's sound, 48 kHz stereo WAV) and adds it to screen recordings, so an agent can check that a game makes sound, not only that it draws.
- **Knows what is in front.** Asks the console itself whether your game, HOME, a system dialog or sleep is in front, instead of guessing from pixels only.
- **Shows its state.** The HOME-button LED on the right Joy-Con / Pro Controller blinks fast during file transfers, fades while commands arrive, and blips while a game runs.

### What the HOME-button LED means

| LED | Meaning |
|---|---|
| Off | Idle, nothing happening |
| Very fast blinking | A file is being copied to or from the console |
| Slow fade in and out | The PC (or agent) is sending commands |
| Short blip every 2 s | A game or app is running |
| Long, bright pulse, repeating | **You need to do something on the console** (e.g. a clock or settings change the agent is not allowed to make); the agent tells you what |

The LED is on the controller's HOME button (right Joy-Con or Pro Controller); controllers without a HOME LED show nothing.

### What a test loop looks like

Made for the loop you repeat hundreds of times when porting a game or engine to the Switch, or developing a homebrew game or app:

| Step | What nx-autodev does |
|---|---|
| Deploy | uploads only the changed files of your build (verified on the console), then starts your NRO |
| Run | captures your app's log output, screenshots and clocks / temperatures while it runs |
| Drive | presses buttons, sticks and touch, or plays a recorded input macro |
| Check | recognises the screen, compares it with a reference image, records a clip |
| Crash | fetches the crash report and turns it into function + file:line, optionally with the last seconds of screen |
| Repeat | reboots the console back to HOME on its own, so long or overnight test runs keep going |

Typical uses: regression checks after each build, performance A/B tests with telemetry, reproducing a crash, letting an AI agent iterate on a port on real hardware.

Several consoles on the same network can be driven at once (e.g. a retail Erista for correctness and an OLED for performance), one agent session per console or one command on all of them. Every command returns one machine-readable result. You can also run commands by hand for one-off jobs (a screenshot, a button press, copying a file, a reboot), but there is no live remote-play view or gamepad-style control.

### Quick start
1. Download the zip from [Releases](https://github.com/SebasKitten/nx-autodev/releases), copy its `atmosphere/` folder to the root of your SD card and reboot the Switch.
2. Get the PC tool: `git clone https://github.com/SebasKitten/nx-autodev`, or give your AI agent this repository's URL (Python 3.8+, nothing to install).
3. Register the console once under a name of your choice (here `myswitch`), then check that everything is set up right:
   ```
   python tools/swkit.py --host 192.168.1.50 setup --save myswitch
   python tools/swkit.py --console myswitch doctor
   ```
   Use your Switch's IP address (System Settings → Internet). `doctor` lists anything that still needs fixing.
4. From then on, every command uses that name. For example:
   ```
   python tools/swkit.py --console myswitch shot frame.jpg      save a screenshot
   python tools/swkit.py --console myswitch press B             press a button
   python tools/swkit.py --console myswitch run myapp.nro       start your homebrew app, capture its output
   ```

### Full comparison with stock sys-botbase

| | stock sys-botbase 2.5 | nx-autodev |
|---|:---:|:---:|
| Buttons, sticks, touch | ✓ | ✓ |
| Screenshot | ✓ (hex JPEG, ~150 ms) | ✓ (binary JPEG, ~45 ms over Wi-Fi) |
| Command round trip | ~100 ms | ~2.5 ms |
| Stable on HOS 22.x next to other sysmodules | ✗ (crashed `am` at boot) | ✓ (2 MiB heap) |
| Knows what is on screen (HOME + selected tile, hbmenu, dialogs, crash dialog, lock screens, profile picker; both themes) | ✗ | ✓ |
| Console state: what is in front (game / HOME / system applet / asleep), from the system, not pixels | ✗ | ✓ `focus` (0.7.0) |
| Screen recordings (MP4) | ✗ | ✓ ~30 fps, ~2 % frame-time cost (~1 % at 10 fps), optional telemetry track |
| Game audio capture (WAV, or AAC muxed into clips), with level check, auto pre-roll and drop / gap report | ✗ | ✓ `audio`, `clip --audio` (0.8.x; needs the title's video capture allowed) |
| A capture that hangs inside the console's recorder is cancelled, not left stuck | – | ✓ (0.8.10, ~3 s) |
| Several tools / agents connected at once | 1 at a time | ✓ 8 clients; over the cap a clear `ERR busy` that swkit retries, never a reset mid-command |
| Version check per test run (`info --expect-kit`) | ✗ | ✓ |
| Last seconds of screen saved when your app crashes (opt-in) | ✗ | ✓ ~0.6 % frame-time cost at 5 fps, only when enabled |
| Visual diff against a reference screenshot | ✗ | ✓ |
| SD files: list / download / upload / sync / delete, any size, uploads SHA-256 verified by the console | ✗ | ✓ (1.3 GB: up 14 MB/s, down 23 MB/s) |
| Follow an app's log file on the SD card | ✗ | ✓ `tail -f` |
| Start your NRO and capture its output | ✗ | ✓ (HOME → hbmenu → nxlink, verified on the console) |
| Crash reports fetched + symbolized (function, file:line) | ✗ | ✓ |
| Remote reboot back to HOME, with NAND / payload / kip guards | ✗ | ✓ (~35 s, wakes the console and passes Screen Lock by itself) |
| Kernel resource monitor (system sessions / events / threads) | ✗ | ✓ |
| Telemetry: clocks, temperatures, battery voltage (current opt-in) | ✗ | ✓ (no measurable overhead) |
| HOME-button LED shows activity (transfer / commands / game running), `led attention` when you must act | ✗ | ✓ |
| Launch an installed title by id (`launch --title`) | ✗ | ✓ |
| Settings check (`doctor`) and Auto-Sleep switch | ✗ | ✓ |
| Several consoles at once, per-session leases; reboots refused while another tool holds the console | ✗ | ✓ |
| Agent tools (MCP server) | ✗ | ✓ |
| Access token, write-protected system folders, memory poke off by default | ✗ | ✓ |
| Watchdog + deadlines: a stuck or deliberately slow client can't hold the service | ✗ | ✓ |

Using an AI agent? Point it at [AGENTS.md](AGENTS.md) (also in the release zip): setup, safety rules, the dev loop and recovery in one file.

### Good to know
- **Keep your game off CPU core 3 while recording or measuring.** The console's Wi-Fi runs on core 3. A game that keeps core 3 busy makes network sends stall for 1-2 s: audio gets gaps, clips stutter. Run the game on cores 0-2 for those tests.
- **Audio needs the game to allow video capture** (most retail games do; homebrew forwarders must set it in their NACP). Some games start silent or mute themselves for a while; `audio` waits for the first sound by default.
- Inputs have no acknowledgement: check the effect with `screen` or a screenshot.

> Experimental. Only for consoles you own.

---

## Technical reference (setup, configuration, commands)

Everything below is written for developers and AI agents that set up and drive consoles. Agents: read [AGENTS.md](AGENTS.md) first.

### Requirements
- Switch with Atmosphère (Erista or Mariko, sysMMC or emuMMC). hekate is needed for remote reboot.
- Erista without a modchip: `atmosphere/reboot_payload.bin` (hekate) present and `power_menu_reboot_function` left at its default `payload`, so a reboot comes back into CFW without RCM. `swkit setup` checks this.
- Console and PC on the same LAN. Python 3.8+ (standard library only), Windows / Linux / macOS. devkitPro `nxlink` only for `swkit run`.

### Layout

| Path | Content |
|---|---|
| `sd/` | Drop-in SD files: `atmosphere/contents/430000000000000B/exefs.nsp` (+ `flags/boot2.flag`); the release zip holds the same files + `AGENTS.md` |
| `AGENTS.md` | Guide for AI agents (setup, rules, loop, recovery) |
| `sysmodule/` | Sysmodule source: sys-botbase 45b6a64 imported unchanged + the nx-autodev changes as commits; build with `make` ([build instructions](src/BUILD.md)) |
| `tools/swkit.py` | The CLI |
| `tools/swkit_mcp.py` | MCP server: swkit as tools for AI agents (`claude mcp add nx-autodev -- python tools/swkit_mcp.py`) |
| `tools/nxmux.py` | PC-wide nxlink stdio listener, routes app output per console (started by `swkit run`) |
| `tools/mock_autodev.py` | Fake console for offline tests |
| `tools/nxbench/` | Small CPU / DRAM load NRO (cores 0-2, frame times) for overhead A/B tests; `crash` argument = deliberate crash for testing `run` |
| `consoles.example.json` | Template for `consoles.json` (git-ignored) |
| `tests/` | `python -m unittest discover -s tests` |

Build `0.9.0`: `exefs.nsp` SHA-256 `0955DD679435182253F50935937B1B640C97C4664D14EFBD9F95ED39627A747E` (built from `sysmodule/`; code identical to 0.8.10; 0.8.10 was `B5251C67309838497DFAE5E070E3174C2131A555ED75767FA0EE67C98D6E40AD`, stuck-read abandon, audio and hbmenu checks verified on the OLED; 0.8.9 was `843FCB5C11C3F7D60C094B259E27EED4F550BFFDD510F10D366C3D5966C5066A`, audio 0 drops with the title on 3 cores; 0.8.8 was `0CCA0A3C7274E03AC4E809598A71AFCBE12440AB375532C88E017BB094B50A1B`, drops 5-7 %; 0.8.7 was `EC3846B00D7406CDAAB98A34FE5F9F7374AD1DAC9E0633E537BBBA1ACA4267A2`, drops 0.2 % with perf in parallel; 0.8.6 was `10344600B5764F84088C9CFD8E488D6F4F5AED7EB2DFFD39D12A9BDA95F70F93`, audio drops 14 %; 0.8.5 was `90D0CD50F3AF4F7CD555C48A2B09110AEAA693271C5DFB45FD4E8D65B89A8837`, 8 clients work on the OLED but audio streams dropped up to 39 % of packets; 0.8.4 was `1BE4E29E35D2E31A148C4DB39CE417D7734C30BF1381722FA857DACFC525FEBB`, streams work on the OLED but some captures were digital silence; 0.8.1 was `149E5B9D5C3E07572C27391095700076B402973FF0878E2CDA64C91A390BF553`; 0.7.0 was `A29B76BDBB0F722BF296F7F2B2F97803AEFC74881CF3369696D66E9E52170746`) (idle: ~0.5 thread wakes/s with an application running). swkit requires the sysmodule at 0.6.3 or newer; stock sys-botbase and other forks are not supported (`info` / `doctor` say so, `install-sysmodule` and `reboot` still work on 0.3+ to update). Tested on Erista (HOS 22.5.0, Atmosphère 1.12.2, Basic White and Basic Black themes) and Mariko (OLED, HOS 22.5.0, Atmosphère 1.12.1).

### First-time setup (agents: do this once per console)
1. Copy the release zip's `atmosphere/` (or this repo's `sd/` contents) to the SD root (replaces an existing sys-botbase), reboot. `swkit --host IP info` must show `"kit": true`.
2. `swkit --host IP setup` reads the console and prints JSON:
   - `boot`: hardware, running NAND (`mode` sys / emu), hekate autoboot, reboot payload, `power_menu_reboot_function`, emuMMC config;
   - `entries`: every hekate entry with its NAND, kips and `stock` flag;
   - `recommended`: the reboot entry (`0` = plain reboot = "boot the way it booted now"), plus a sysmodule dry run of it;
   - `question`: set when the choice is the user's (e.g. no autoboot and several usable entries). **Ask the user, then run `setup --entry N [--list L]`.** `warnings` lists things the user must fix (e.g. a missing reboot payload).
3. `swkit --host IP setup --save NAME` writes host and reboot settings to `consoles.json`. From then on: `--console NAME`.
4. Optional, recommended on shared networks: an access token (see Security).
5. Console settings for unattended use: Auto-Sleep **Never**, charger connected, fixed IP (DHCP reservation), Screen Lock ("press the same button three times") may stay on: the unlock handles it (0.4.6+). Put the game whose tile opens hbmenu via title override (R held) on HOME tile 0, or set `tile`.

`consoles.json` (current folder, `$SWITCH_CONSOLES`, or `~/.config/nx-autodev/`):
```json
{
  "erista": {"host": "192.0.2.10", "reboot_entry": 0, "reboot_list": 0, "hw": "erista", "tile": 0, "token": ""},
  "oled":   {"host": "192.0.2.11", "reboot_entry": 2, "reboot_list": 0, "hw": "mariko", "tile": 0, "kipmatch": "hoc"}
}
```
Keys: `host`, `port` (6000), `reboot_entry` / `reboot_list` (0/0 = plain reboot), `hw`, `tile`, `token`, `kipmatch` (opt-in kip check, e.g. an overclock kip), `chainok` (Erista booted by a modchip: skip the reboot-payload check).

### Several consoles at once
- No limit on the number of consoles. Each one has its own address, sysmodule, lease and ALERT file; give each a name in `consoles.json` and pass `--console NAME`.
- One command on several consoles: `--console a,b[,c]` runs it on each in parallel (one child process per console) and prints one JSON object: `{"ok", "codes": {name: exit}, "results": {name: result}}`; exit = the worst child code. Output paths are made per console: folders (`--out`, `--fetch`, `--frames`) get a `<name>` subfolder, files (`shot`, `grid`, `perf --out`, `get`, `macro record`) get `.<name>` before the extension. Example: `swkit --console oled,erista run app.nro --perf-every 1`.
- Several agents on one PC: share one state folder (`SWITCH_KIT_STATE`) so they see each other's leases. `run` / `reboot` / `install-sysmodule` take the lease themselves; take one with `swkit lease take --tag RUN` for longer sessions. Exit 3 = another owner drives that console.
- Per console: at most 3 open connections (a 4th drops the least recently active one); `swkit` uses one short connection per command.
- App output (`printf` via `nxlinkStdio()`) always goes to TCP 28771 on the PC, so one listener per PC must own that port. `swkit run` starts a shared one, `tools/nxmux.py`, on first use. Each run registers its console's IP, and nxmux writes that console's output into the run's `stdio.log`, so runs on several consoles work in parallel. A mux that `run` started exits by itself 60 s after the last stream and live registration, so TCP 28771 is free for other tools between runs; `swkit mux start [--idle-exit S]` keeps one running (stay-up mode, default 1 h without a stream, 0 = never), `swkit mux stop` ends it. Launchers that upload with plain `nxlink -s`: see *External launchers / CI* below. Windows: allow Python inbound on private networks, or no output arrives (`hint` in the run result). `--stdio direct` = nxlink's own server (one run per PC).

### Commands
```
swkit setup [--entry N --list L] [--kipmatch S] [--chain-ok] [--save NAME]   first run: boot setup -> reboot entry
swkit info | sysinfo                         state, build features, firmware, battery, temperature, heap
swkit sysinfo --wake-rate SECS               sysmodule thread wakes/s over SECS (0.6.6+)
swkit do STEPS.txt [--var K=V] [--out DIR] [--dry] [--trace]   step file: swkit commands + set/sleep/retry/try/expect/
                                             save/keep/on-fail; one short JSON result (AGENTS.md §8, recipes/)
swkit doctor [--no-net] [--launch-warn N]    one report: reachability, sysmodule, settings (auto-sleep, Screen Lock, theme),
                                             SD space, launches since boot, reboot plan, lease, nxlink, console -> PC stdio path
swkit screen [--settle S]                    home(+tile) | hbmenu | dialog | error | start | lock3 | picker | dark | other
                                             (0.7.0: with a title running, console focus state decides dialog vs other; dialog_source=state|image; wait stays image-only)
swkit focus                                  0.7.0: what is in front from console state: app | home | applet | asleep | none
swkit audio out.wav --seconds 10             0.8.0: record the running title's audio (grc:d, 48 kHz s16 stereo); title NACP must allow video capture
                                             --preroll auto[:S] (default; skip leading silence, wait ≤ S s) | N; --raw (write <out>.raw first); writes <out>.meta.json (gaps, timeline)
swkit grcprobe video|audio [s]               0.8.2: count grc:d packets without keeping data (is capture possible for this title?)
                                             0.8.10: abandoned / gen (blocked reads cancelled); test modes --force (no title checks), --begin-none
swkit info --expect-kit 0.9.0                0.8.5: exit 5 unless the sysmodule is that version
swkit clip out.mp4 --seconds 10 --audio      0.8.0: clip with the console audio muxed as AAC
                                             (--settle: two matching frames first; use before acting on dialog)
swkit launch --title 0100XXXXXXXXXXXX       find the title's HOME tile (0-5), select it, launch (R held -> hbmenu), verify title
swkit led [auto|off|on|slow|fast|triple|game|attention]
                                             HOME-button LED; automatic since 0.6.9 (fast blink = transfer, slow fade =
                                             PC commands, 200 ms blip every 2 s = app running, off = idle); attention =
                                             operator must act on the console; a state pins it until `led auto`
swkit wake [--unlock]                        HOME presses until the screen is lit (closes the crash dialog with A);
                                             --unlock also passes Start / Screen Lock
swkit shot out.jpg | grid out.png | pixel X Y ... | hash
swkit wait --screen hbmenu | --change | --hash H [--timeout s]
swkit press A [--hold ms] [--times n] [--with-held R] | stick LEFT 0 32767 --ms 800 | touch X Y
swkit launch [--tile N] [--no-override]      start the HOME tile from the console: HOME + tile verified, R held, picker -> hbmenu
swkit run app.nro [args] --shot-every 10     launch -> hbmenu -> NetLoader -> nxlink; stdio log + screenshots in a run folder
          [--stdio mux|direct|none]          mux (default) = shared PC-wide listener, parallel consoles OK
          [--perf-every S]                   telemetry into perf.csv (+ min/avg/max in the result)
          [--elf F] [--no-crash]             after the run: new Atmosphère crash report -> fetched, symbolized
                                             (.elf next to the .nro by default), crash dialog closed, exit 1
          [--reboot-after N]                 reboot first when the console has N+ application launches since boot
          [--clip-on-crash | --clip-always]  opt-in: last --clip-seconds (10) at --clip-fps (5) kept in memory,
                                             crash_clip.mp4 saved when the app crashes (clip.mp4 after every run)
swkit perf [--every S] [--duration S] [--out F.csv]   clocks, SoC / PCB temperature, battery voltage (current only with allow_fuelgauge)
swkit symbolize REPORT --elf F [--module M]  an Atmosphère crash report -> function + file:line per frame (addr2line)
swkit macro play FILE [--speed X] [--dry] | macro record FILE [--duration S] [--hz N]
swkit mux [status|start [--idle-exit S]|stop]   the PC-wide stdio listener (no console needed)
swkit mux register --log F [--ttl S] | refresh [--ttl S] | unregister   route a console's stdio for your own launcher
swkit close                                  close the running title (verifies the close dialog before A)
swkit ls DIR | get REMOTE LOCAL | put LOCAL REMOTE | rm REMOTE  [--force for protected paths] | crashes [--fetch DIR]
                                             get: a file, or a whole folder into LOCAL; rm: one file or one empty
                                             folder (never recursive, no wildcards)
swkit tail REMOTE [-n N] [-f [--interval S] [--duration S] [--out F]]   an SD log file; -f follows it as it grows
swkit clip out.mp4 [--seconds S] [--fps F] [--keep-frames | --frames-only]   screen recording (ffmpeg: $FFMPEG or PATH)
          [--perf S]                         telemetry every S s: out.perf.csv + .srt, muxed as a subtitle track
swkit diff REF.png [--mask X0,Y0,X1,Y1]... [--threshold N] [--max-changed P] [--heatmap F] [--save F] [--fail]
                                             live screen vs a `grid` PNG: changed %, mean difference, dHash distance
swkit settings [--auto-sleep never|1m..30m] [--docked-sleep never|1h..12h]   show / change Auto-Sleep (old value returned)
swkit resources                              kernel resources in use: System group (am, qlaunch, sysmodules) + applet pool
swkit sync LOCAL_DIR SD_DIR [--dry] [--size-only] [--verify] [--delete]
                                             upload only changed files: size, then SHA-256 on the console; a
                                             per-console manifest skips hashing of files unchanged since the last
                                             sync (--verify hashes all); --delete removes remote files not present locally
swkit reboot [--entry N --list L] [--dry] [--kipmatch S] [--nand-any] [--chain-ok] [--no-script-presses]
swkit recover | lease take|release|show | alert [--clear] | bench | install-sysmodule NSP [--reboot]
global: --console NAME[,NAME...] | --host IP [--port P] | --token T | --brief (short JSON, also $SWITCH_BRIEF=1)
```

**External launchers / CI.** A script that boots with plain `nxlink -a <console> -s app.nro` (no `swkit run`) can still get each boot's output in its own file through the shared listener:
```
swkit --console oled mux register --log boots/run42.log --ttl 900   # starts the listener if needed
nxlink -a 192.168.1.50 -s  app.nro                                  # its own server fails to bind (expected)
swkit --console oled mux refresh --ttl 900                          # only for gaps longer than the lease
swkit --console oled mux unregister                                 # when the batch is done
```
Without swkit, write two files into `<SWITCH_KIT_STATE>/nxmux/`: `<console_ip>.target` (the log path) and `<console_ip>.lease` (expiry as Unix seconds); delete both to unregister. The listener appends the console's stream to the target and writes `<console_ip>.closed` when it ends. An auto-started listener stays up while a stream is open or a lease is live, and exits 60 s after that; a crashed launcher holds it at most until its lease runs out (a `.target` without `.lease` counts for 15 min). Why it stopped is written to `mux.log`. `register` refuses when a listener for another state folder already owns the port, instead of starting a second one. Protocol details: `tools/nxmux.py`.

**Crash reports.** `run` lists `atmosphere/crash_reports/` before the launch and checks it after the app ends. A new report is downloaded into the run folder and symbolized: PC exactly, LR / stack return addresses at offset −4 (the call site), frames of other modules skipped. `addr2line` comes from `$ADDR2LINE`, PATH, `$DEVKITPRO/devkitA64/bin` or next to nxlink. Result: `crash.backtrace` like `"PC: crash_now (source/main.c:35) +0x22c"`. The error dialog ("The software was closed because an error occurred.", screen class `error`) is closed with A, so the next run can start.

**Telemetry (`perf`, `run --perf-every`).** Each sample is one `perfStat` query: CPU / GPU / EMC clocks (clkrst), SoC and PCB temperature (ts), battery %, charger and voltage (psm); battery current from the MAX17050 fuel gauge over raw i2c only when `config/nx-autodev/allow_fuelgauge` exists (0.6.8: raw reads share the bus with ptm / psm), performance mode, running title. No screen capture, no debugger, no memory reads. Off unless asked for. Overhead, measured on the OLED with `tools/nxbench` (3 threads on cores 0-2, ALU + 8 MiB DRAM walk, ~8.2 ms frames, 20 s per arm, 7 runs):

| Arm | Mean frame (µs) | p99 per core (µs) |
|---|---|---|
| no telemetry (3 runs) | 8173 / 8178 / 8173 | 9041 – 9385 |
| `--perf-every 1` (default rate, 2 runs) | 8172 / 8138 | 8750 – 9303 |
| 10 Hz stress (2 runs) | 8190 / 8180 | 9196 – 9499 |

The differences are within run-to-run noise (±0.4 %). A sample takes ~6 ms of the sysmodule's time on core 3 (where it is pinned; applications get cores 0-2), i.e. 0.6 % of core 3 at 1 Hz.

**Recording cost.** Every screen capture is a capture call in the sysmodule (core 3) plus a JPEG encode, and the running app loses a little memory bandwidth. Measured on the OLED with `tools/nxbench` (20 s per arm, mean frame ~8.15 ms):

| Arm | Mean frame (µs) | Cost |
|---|---|---|
| no capture (3 runs) | 8138 / 8163 / 8124 | |
| `run --clip-on-crash` ring, 5 fps (3 runs) | 8176 / 8201 / 8205 | +0.6 % |
| `clip --fps 10` | 8242 | +0.9 % |
| `clip`, full rate (~30 fps) | 8350 | +2.2 % |

`--clip-on-crash` is therefore off by default. The ring lives in PC memory (10 s at 5 fps ≈ 50 JPEGs); nothing is written unless the app crashes (or `--clip-always`).

**Visual diff.** `swkit grid ref.png` saves the 160x90 screen grid; `swkit diff ref.png` later compares the live grid with it (any 8-bit PNG works; it is resampled to 160x90). A pixel counts as changed when a channel differs by more than `--threshold` (24); `match` is `changed_pct <= --max-changed` (2 %). Animated parts of a screen (hbmenu's wave band and clock: ~2.7 % on an untouched hbmenu) need `--mask` or a higher limit.

**Macros.** One step per line, `#` comments:
```
press B [ms]          tap (optional hold time)     down B / up B        hold / release
stick LEFT|RIGHT x y [ms]                          touch x y
wait S                screen CLASS [timeout]       shot FILE.jpg
```
`play` releases every held button and centres both sticks at the end, also on errors or Ctrl+C. `record` polls the console's physical controllers (handheld + players 1-8) at `--hz` (default 30) and writes the same format; taps shorter than the poll interval are kept (the sysmodule reports every button in hid's sample history since the previous poll, so poll at 20 Hz or more).
Every command prints one JSON object. Exit codes: 0 ok, 1 error, 2 usage, 3 busy (lease / ALERT), 4 timeout, 5 refused (auth, protected path, unexpected screen), 6 not back after a reboot, 7 never went down, 8 connection lost without uptime reset, 9 unreachable, 10 reboot guard refused (NAND / stock entry / kip / reboot chain), 11 back but not on HOME with the launch tile (ALERT written).

Environment: `SWITCH_HOST`, `SWITCH_PORT`, `SWITCH_CONSOLE`, `SWITCH_CONSOLES`, `SWITCH_TOKEN`, `SWITCH_OWNER` (lease owner id), `SWITCH_KIT_STATE` (leases, ALERTs, frames, run folders, `nxmux/` registrations + `mux.log`), `NXLINK` / `DEVKITPRO`, `SWITCH_NXMUX_PORT` (tests only; consoles always use 28771).

Uploads to several consoles run in parallel (one TCP connection each, nothing shared on the PC); the Wi-Fi airtime is shared. Measured with a PC on 1 Gbit Ethernet, 64 MB random file: OLED alone 14.5 MB/s, Erista alone 9.4 MB/s, both at once 8.0 + 8.3 MB/s (16.3 MB/s combined).

Measured over Wi-Fi (OLED / Erista): command 2.4–2.7 ms, 10 pipelined commands 3–5 ms, screenshot ~44 ms, screen grid ~45 ms, reboot to HOME 33–38 s. 0.6.1, OLED: `launch` → app process 2.5 s, hbmenu on screen 4.3 s. OLED, 1.3 GB file: upload 14.3 MB/s, download 23.4 MB/s (`put` / `sync` uploads are hashed on the console while they are written and compared with the PC's hash, at no measurable cost: 64 MB in 4.4 s = 15 MB/s with and without; `get` reports the SHA-256 of what it received). Erista: SD upload 6.7–9.5 MB/s, unchanged 22 MB `sync` 1.2 s.

Clients: since 0.8.5 the sysmodule accepts 8 clients (0.3.3–0.8.4: 3). Over the cap it drops a client idle for ≥30 s; if every client was active in the last 30 s, the newcomer gets `ERR busy` and swkit retries with backoff for `SWKIT_BUSY_WAIT` s (default 20) before exiting 3. Before 0.8.5 the oldest client was reset even mid-command (WinError 10054 / "did not answer rebootCaps").

Per-arm version check: `swkit info --expect-kit 0.8.6` prints one `kit=<have> expect=<want> OK|MISMATCH` line and exits 5 on a mismatch.

### Audio capture gate (grc:d)
Before trusting `audio` / `clip --audio` on a console, run once per kit version and title build:
1. `swkit info --expect-kit <ver>` (0.8.4 or newer: earlier kits break the second stream per boot).
2. Title NACP `video_capture` (offset 0x3035, not 0x3034 = screenshot) must be non-zero: `swkit grcprobe video 3` refuses with "NACP video_capture=0" otherwise. Forwarders must set it.
3. Title running for ≥30 s (not HOME): `swkit grcprobe audio 5` → `pkts` > 0, `stuck` 0.
4. `swkit audio a.wav --seconds 10` → `ok` true, `drop_pct` 0 (each dropped packet is a ~21 ms hole spliced out of the WAV), `first_sound_s` 0 and `peak_dbfs` above −60 while the title makes sound. Make sure it really does: a test harness may mute its own output (the BeamNG port's hidden reference run is muted for ~200 s; gate runs add `noref=1` to the title args) and the title's own level log, if it has one, is the reference. Packet counts alone prove nothing: all-zero PCM with rc 0 / drops 0 is what grc:d delivers while the title is muted (OLED 2026-12-16; the silence seen then fell in the muted run). Since 0.8.5 swkit reports that as `ok: false` "digital silence" (`clip --audio`: `audio_error`).
5. `swkit clip c.mp4 --seconds 10 --audio` → ffprobe shows h264 + aac streams.
VALID = all five. Keep the console's core 3 free: a title that runs heavy work on core 3 starves the system's Wi-Fi / socket services there, and network sends stall for 1-2 s (OLED 2026-12-16, BeamNG port heavy pair on 4 cores: 0 Wi-Fi bars in the stall seconds, up to 20 % of packets dropped; with `cores=3`: 0 drops, sends ≤ 6 ms). For the BeamNG port, gate runs use `cores=3 noref=1`. This applies to any streaming over the kit (`audio`, `clip`, `perf`), not only audio. `audio` reports `gaps` ([t_s, s] spliced out of the WAV, also in `<wav>.meta.json`) when drops happen. Keep the default reader core (2); core 0 dropped ~4 % of packets under a busy game (OLED, 2026-12-16). grc:d `Begin` runs once per boot (the kit tracks it); a reader blocked inside grc:d returns only when the title sends data or exits, so commands time out and report `stuck=1`, and later calls are refused until then.

### Remote reboot
- `entry 0` = plain reboot: hekate boots its autoboot entry (or Atmosphère boots directly from a non-hekate reboot payload). This is the default; `swkit setup` tells you whether it is safe on this console.
- `entry N` (1-based in file order, `[config]` excluded; `list` 0 = `bootloader/hekate_ipl.ini`, 1 = `bootloader/ini/*.ini`): Mariko does a plain reboot when N is hekate's autoboot entry, otherwise it writes hekate's RTC reboot reason (N ≤ 15). Erista always lands on hekate's autoboot entry, so N must be that entry (the payload route that could change it hung the sysmodule; `--payload` forces it).
- Guards, checked on the console before anything is written:
  - **NAND**: the target entry must boot the NAND that is running (emuMMC stays emuMMC, sysMMC stays sysMMC). Running mode from Atmosphère (spl config 65007); target from `emummcforce=1` / `emummc_force_disable=1` in the entry, else `emummc/emummc.ini` `enabled`. `--nand-any` overrides.
  - **Stock**: an entry with `stock=1` is refused (no CFW, no remote access afterwards).
  - **Chain** (Erista): refused when `reboot_payload.bin` is missing, when `power_menu_reboot_function` is not `payload`, or when the payload is hekate without an autoboot entry. `--chain-ok` for consoles booted by a modchip.
  - **Kip** (opt-in): with `kipmatch` set, the target entry must load a kip whose path contains it.
- Confirmed only when the command's connection dies **and** the uptime afterwards is lower than the time since the command.
- **Auto-unlock** (no PC presses needed): the sysmodule writes `config/nx-autodev/unlock_once` before rebooting. After boot it classifies the screen from its layout every 1 s (same rules for Basic White and Basic Black): black → HOME every 2.5 s to wake (HOS turns the display off ~1 s after showing the lock screen); Start screen → **ZR**, Screen Lock screen → **ZR ×3** (any button unlocks; ZR does nothing on HOME or in dialogs, so a misread frame cannot launch a tile or confirm a prompt); HOME → done. It stops on HOME, when an application starts, or after 200 s, and logs to `unlock_once.log`. Measured (0.6.1): OLED with Screen Lock 12 s, Erista without 2.4 s after the system menu starts.
- `swkit reboot` then waits for HOME with the launch tile (ZR on Start frames, R+A on the profile picker, HOME on a dark screen), keeps the frames, and writes an ALERT file if it does not get there.

### Protocol (TCP 6000)
Plain text, one command per line (`\r\n`), replies end with `\n`; binary replies have a text header with the byte count. SD paths are relative to `sdmc:/` (no `..`, empty or `.` components) and escaped: space → `%20`, `%` → `%25` (any `%XX` is decoded; control characters are refused). `fileList` / `fileHash` print names decoded.
```
getVersion                 -> 2.5
click A | press A | release A | setStick LEFT x y | touch x y | touchDraw x1 y1 x2 y2 ... | clickSeq ...
pixelPeek                  -> JPEG as hex                          pixelPeekBin -> "JPG <n>\n" + n bytes
screenGrid [W H]           -> "GRID W H\n" + W*H*3 RGB bytes (default 160x90)
pixelAt x y [x y ...]      -> "RRGGBB ..."                          screenHash -> "HASH <16 hex>"
screenClass                -> "CLASS black|start|home|dialog|picker|lock3|other tile=<n|-1>"
launchTile N [R|none]      -> "OK pid=.. title=.. ms=.. override=0|1 picker=n" | "ERR ...; no input sent"
audioStream <s> [core=] [prio=] [force] [begin=skip] -> "AUDIO rate=48000 ch=2 bits=16 seconds= core= begun=new|boot|proc sndbuf= ring=" (sndbuf / ring since 0.8.6), then (u32 LE len + PCM s16)*, 0, "AUDIO END bytes= pkts= frames= drops= ts0= ts1= rc= stuck=", connection closes (0.8.0+)
focus                      -> "FOCUS state=app|home|applet|asleep|none|unknown app=<tid> front=<program id>"  (0.7.0+; pdm focus events +
                              library-applet processes; app = no system screen over the title)
appTiles                   -> "TILES n=<k> <tid> ..."  (HOME tile order, most recent first; 0.6.8+)
led [auto|off|on|slow|fast|triple|game|attention] -> "OK ..."  (HOME-button LED; auto = automatic, 0.6.9+)
sysinfo                    -> "SYSINFO fw=.. ams=.. hw=.. uptime=.. battery=.. charger=.. perf=.. temp_mc=.. heap_free=.. heap_used=.. title=.. launches=.. wakes=.."  (wakes: sysmodule thread wakes since boot, 0.6.6+)
perfStat                   -> "PERF cpu_hz= gpu_hz= emc_hz= soc_mc= pcb_mc= battery= charger= batt_ma= batt_avg_ma= batt_mv= fuel_gauge= perf= launches= title= uptime= us="
sysCheck                   -> "CHECK sleep_handheld= sleep_console= screen_lock= theme= sd_free= sd_total= launches= uptime="
setSleep H C               -> "OK sleep_handheld=old->new sleep_console=old->new" (plans 0-5, 5 = Never; raw 6-7 accepted; -1 keep)
resStat                    -> "RES sys_<mem|threads|events|tmem|sessions>=cur/limit applet_<...>=cur launches=n"
netTest IP PORT [WORD]     -> console connects to IP:PORT, sends "nx-autodev netTest WORD" -> "OK connected ms= sent=" | "ERR connect errno="
inputState                 -> "INPUT buttons=0x.. seen=0x.. lx= ly= rx= ry=" (seen = buttons since the previous inputState)
fileList DIR [force]       -> "F <size> <name>" / "D - <name>" ... "END <n>"
fileGet PATH [force] [off=B] [max=N] -> "FILE <n> size=<total>\n" + n bytes (a part with off / max; connection closed on a read error)
filePut PATH N [force]     -> N raw bytes after the line -> "OK N sha256=<hex> ..." (written to .tmp, swapped in via .bak; N up to 1 TiB,
                              FAT32 cards stop at 4 GiB - 1; a bad or protected path is refused before the payload and the
                              connection closed; a write error or < 64 KB per 10 s closes it too)
fileHash PATH [PATH ...]   -> "<sha256|-> <size|-1> PATH" per path, then "END <n> us=<t>"
fileDel PATH [force]       -> "OK" (file) | "OK dir" (empty folder; never recursive)
bootInfo                   -> "BOOT hw=.. mode=sys|emu|? autoboot=.. ..." + "ENTRY list=.. n=.. nand=.. stock=.. kips=.. name=.." + "END <n>"
rebootCaps                 -> "rebootTo 1 ... uptime=<s> kit=<version> auth=0|1 memory=0|1"
rebootTo E L [dry] [nounlock] [nandany] [chainok] [kipmatch=S] [hw=erista|mariko] [payload]
auth TOKEN                 -> "OK" | "OK no token" | "ERR auth (connection closed)"
```
A command line has at most 256 words and must arrive within 5 s; `touch` / `touchDraw` take at most 64 points, `touchHold` at most 60 s, and a touch / key / `clickSeq` sent while the previous one runs answers `ERR busy`. Input commands have no acknowledgement: verify with a screen read. Upstream `getTitleID` attaches a debugger to the running app; `swkit` reads the title from `sysinfo`. Socket limits (HOS 22.5, `sb_efficiency = 1`): 4 client sockets (3 clients + one kept free for accept); a socket the sysmodule dropped stays allocated until the client closes it, so close on EOF.

### Security
Without a token the service is open to the LAN. Files in `sdmc:/config/nx-autodev/`:
- **`token`** (first line, 8–64 printable characters): every client must send `auth <token>` first; a wrong token closes the connection. Unauthenticated connections are closed after 10 s and are the first to make room when a 4th client connects; they can never push out a logged-in client that was active in the last 30 s. Set it with `swkit put token.txt config/nx-autodev/token --force`, reboot, then pass `--token` / `SWITCH_TOKEN` / consoles.json `"token"`. Plain text: it keeps others out, it is not encryption.
- **`allow_memory`** (empty file): enables upstream's `peek*` / `poke*` / `pointer*` / `freeze*`; off by default.
- **Write-protected** (need `force`): `atmosphere/`, `bootloader/`, `Nintendo/`, `emummc/`, `config/nx-autodev/`, `payload.bin`, `boot.dat`, `boot.ini`, `exosphere.ini`, `hbmenu.nro`. **Read-protected**: `Nintendo/`, `emummc/`, `backup/`, `config/nx-autodev/`. A top-level name containing `~` (a possible FAT short alias such as `ATMOSP~1`) counts as protected for both; path components ending in `.` or a space are refused. A protected file replaced with `force` is journaled, so a power loss between the two renames restores the old file at the next boot. `force` is a plain argument: these rules prevent mistakes, they are not access control (use the token for that).

### Implementation changes against stock sys-botbase 2.5

| Change | Why |
|---|---|
| Heap 4.5 MiB → 2 MiB, `sb_efficiency = 1`, capture buffer reserved once, small thread stacks | Stock crashed `am` at boot on HOS 22.5 next to other sysmodules, and lost screenshots in a fragmented heap. |
| Replies flushed at once, no loop sleep (poll wakes on data), several queued lines handled per wake | ~100 ms → ~2.4 ms per command; 10 pipelined commands ~4 ms. |
| Capture via one reserved buffer, per-client timeouts, line / upload framing checks, leak fix | One bad client or a refused capture no longer breaks the service. |
| Screen commands (`screenGrid`, `screenClass`, ...) | The console recognises HOME / Start / dialogs / picker itself, in both themes. |
| `sysinfo`, file commands, `bootInfo`, `rebootTo`, auto-unlock, `launchTile` | Files, health, reboot back to HOME and app launch without touching the console. |
| `perfStat`, `sysCheck`, `netTest`, `inputState`, launch counter | Telemetry without capture, a settings check, a console → PC firewall test, macro recording, and "reboot before R+A launches start failing". |
| Token, memory commands off by default, protected paths, 3-client cap, release held buttons on disconnect | Keeps casual LAN clients and crashing scripts from doing damage. The token is plain text and the protected-path list guards against mistakes, not attackers (`force` is a plain argument). |
| Bulk data sent in 32 KB poll-gated pieces; watchdog thread (45 s without progress → the client socket is shut down); per-line and upload-rate deadlines; non-blocking `netTest` connect; busy replies instead of waiting on input locks; clamped `configure` values | A single large `send()` could block forever inside the console's socket service and freeze the sysmodule; slow or stalled clients could hold the single-threaded service. |
| `setSleep`, `fileGet off= max=` | Auto-Sleep switch for unattended use; reading the end of a growing log. |

### Licence and attribution
Based on [sys-botbase](https://github.com/olliz0r/sys-botbase) by olliz0r and contributors, commit `45b6a6419624ed1a1f34aabc9f37336d5f130e61` (v2.5), GPL-3.0. nx-autodev is a separate program based on that code, not a replacement for or an update of sys-botbase. This repository (binary, sysmodule source, tools, tests, docs) is GPL-3.0; see [LICENSE](LICENSE) and [NOTICE](NOTICE). Corresponding source = `sysmodule/` (upstream's copyright headers and LICENSE kept; `git diff` against the import commit shows every change). hekate boot-config / RTC reboot-reason formats follow hekate's public source.
