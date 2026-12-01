# switch-autodev-kit

Remote control of a Nintendo Switch running custom firmware, for homebrew / game development on real hardware by scripts and AI agents: input, screenshots, screen recognition, app launch, SD file transfer, remote reboot and health checks over Wi-Fi.

- **Sysmodule**: a fork of [olliz0r/sys-botbase](https://github.com/olliz0r/sys-botbase) v2.5 that stays stable on HOS 22.x, answers in ~10 ms, recognises screens on the console, transfers files and reboots remotely.
- **`swkit`**: one Python CLI (standard library only, Windows / Linux / macOS) with JSON output, input safety, console leases and verified reboots. Works with stock sys-botbase too (fewer features).
- **Agent docs**: [AGENTS.md](AGENTS.md) (rules) and [docs/AUTOMATION_GUIDE.md](docs/AUTOMATION_GUIDE.md) (setup and dev loop).

> Experimental. Use only on consoles you own. Remote reboot writes hekate's RTC reboot reason (Mariko); always try `--dry` first.

## Layout

| Path | Content |
|---|---|
| `sd/` | Drop-in SD card files (the sysmodule) |
| `src/` | Patch against upstream + [build instructions](src/BUILD.md) |
| `tools/swkit.py` | The CLI |
| `tools/jpegdc.py` | DC-only JPEG decoder (screen recognition on the PC with stock sys-botbase) |
| `tools/mock_botbase.py` | Fake sys-botbase for offline tests (kit or `--stock` behaviour) |
| `consoles.example.json` | Console names → address, reboot entry, launch tile |
| `tests/` | `python -m unittest discover -s tests` |

## Install

Requirements: Atmosphère, hekate (for remote reboot), console and PC on the same LAN, Python 3.8+ on the PC.

1. Copy `sd/` to the SD root (replaces an existing sys-botbase in `atmosphere/contents/430000000000000B/`). Reboot.
2. On the PC:
   ```
   python tools/swkit.py --host <console-ip> info
   ```
   `"kit": true` and a `sysinfo` block mean this build is running.
3. Optional: copy `consoles.example.json` to `consoles.json` and use `--console NAME` (or set `SWITCH_HOST`).

Later updates can be installed remotely: `swkit install-sysmodule sd/atmosphere/contents/430000000000000B/exefs.nsp --reboot`.

Build `0.3.2`: `exefs.nsp` SHA-256 `3AB07A37FE9D62179051AC8BBAD5DCBAFF14A2AEDE624DF386CD6947541BE260`. Tested on Erista (HOS 22.5.0, Atmosphère 1.12.2); earlier builds also on Mariko/OLED.

## swkit at a glance

```
swkit info | sysinfo                         state, build features, firmware, battery, temperature, heap
swkit shot out.jpg                           screenshot (binary transfer)
swkit screen                                 home(+tile) | hbmenu | dialog | start | lock3 | picker | dark | other
swkit grid out.png | pixel X Y ... | hash    160x90 block colours, colour at a point, 64-bit screen hash
swkit wait --screen hbmenu | --change | --hash H   wait for a state (timeout -> exit 4)
swkit press A [--hold ms] [--times n] [--with-held R]
swkit stick LEFT 0 32767 --ms 800 | touch X Y [X Y ...]
swkit run app.nro [args] --shot-every 10     HOME -> hbmenu -> NetLoader -> nxlink, stdio log + screenshots
swkit close                                  close the running title (verifies the close dialog before A)
swkit ls DIR | get REMOTE LOCAL | put LOCAL REMOTE [--force] | rm REMOTE | crashes [--fetch DIR]
swkit sync LOCAL_DIR SD_DIR [--dry] [--size-only]   upload only changed files (SHA-256 compared on the console)
swkit reboot [--entry N --list L] [--dry]    rebootTo, verify by uptime, auto-unlock, back to HOME
swkit recover                                fix "screenshot returns nothing" (library applet in front)
swkit lease take|release|show | alert [--clear] | bench | install-sysmodule NSP
```

Measured on an Erista (Wi-Fi, 0.3.1): command round trip 10 ms, screenshot 64 ms (131 KB JPEG), screen grid 50 ms (23 ms capture + 12 ms decode on the console), SD upload 6.7–9.5 MB/s for 20–200 MB files (Wi-Fi bound; 0.3.0: 6.5), `sync` of an unchanged 202-file / 22 MB folder 1.2 s, reboot to HOME ~35 s with the auto-unlock. Stock 2.5 for comparison: ~100 ms round trip, ~150 ms screenshot.

## Differences from stock sys-botbase 2.5

| Change | Why |
|---|---|
| Heap 4.5 MiB → 2 MiB, `sb_efficiency = 1` | Stock crashed `am` at boot (OutOfResource) on HOS 22.5 next to other sysmodules. |
| Capture buffer (0x7D000) reserved once; unused thread stacks 0x1A000 → 0x8000 | Stock allocated it per `pixelPeek`; in a fragmented heap screenshots stopped working for good. |
| `pixelPeek` falls back to the regular JPEG screenshot; errors answer `ERR ...` | The debug capture is sometimes refused (rc 0x668ce). |
| Replies are flushed immediately; main loop sleep 50 → 5 ms; chunked hex output | Stock answered only when the next line arrived and slept 50 ms per line: ~100 ms per command. Now ~10 ms. |
| Per-client socket timeouts; `args.c` leak fixed | One stalled client no longer blocks others; free memory stays flat. |
| New: `screenGrid`, `pixelAt`, `screenHash`, `screenTiming`, `pixelPeekBin` | Screen recognition on the console (DC-only JPEG decode, 160×90 block colours) and binary screenshots. |
| New: `sysinfo` | Firmware, Atmosphère, hw type, uptime, battery, charger, perf mode, temperature, heap, running title. |
| New: `fileList`, `fileGet`, `filePut`, `fileHash`, `fileDel` | SD access without FTP (`filePut` writes `<path>.tmp` and swaps it in via `<path>.bak`, so the target is never missing; receive and SD write overlap; `atmosphere/`, `bootloader/`, `Nintendo/`, `emummc/` need `force`). |
| Framing hardening | Lines over 22 KB, a malformed `filePut` size or an incomplete upload close the connection, so upload bytes are never run as commands. Paths with empty or `.` components are refused. |
| New: `rebootCaps`, `rebootTo`, one-shot auto-unlock | Remote reboot into a hekate entry and back to HOME without touching the console. |

Free heap with all features: ~40 KB, stable (no growth over 150 mixed commands).

## Protocol

Plain text over TCP 6000, one command per line (`\r\n`), replies end with `\n`. Binary replies have a text header with the byte count. Paths are relative to `sdmc:/` (no spaces, no `..`).

```
getVersion                 -> 2.5
getTitleID                 -> running application id (zeros / empty = none)
click A | press A | release A | setStick LEFT x y | touch x y | touchDraw x1 y1 x2 y2 ...
pixelPeek                  -> JPEG as hex (stock-compatible)
pixelPeekBin               -> "JPG <n>\n" + n bytes
screenGrid [W H]           -> "GRID W H\n" + W*H*3 RGB bytes (default 160x90)
pixelAt x y [x y ...]      -> "RRGGBB ..." (8x8 block colours, max 32 points)
screenHash                 -> "HASH <16 hex>"
sysinfo                    -> "SYSINFO fw=... ams=... hw=... uptime=... battery=... charger=... perf=... temp_mc=... heap_free=... title=..."
fileList DIR               -> "F <size> <name>" / "D - <name>" ... "END <n>"
fileGet PATH               -> "FILE <n>\n" + n bytes
filePut PATH N [force]     -> send N raw bytes right after the line -> "OK N total_us=.. rx_us=.. wait_us=.. wr_us=.. alloc_us=.. thread=0|1"
fileHash PATH [PATH ...]   -> "<sha256|-> <size|-1> PATH" per path, then "END <n> us=<t>"
fileDel PATH [force]       -> "OK"
rebootCaps                 -> "rebootTo 1 ... uptime=<s>"
rebootTo E L [dry] [nounlock] [payload] [kipmatch=S] [hw=erista|mariko]
```
Security: the service is unauthenticated. Anyone on the LAN can read/write the SD card, reboot the console and use upstream memory peek/poke; use it on a trusted network only.
Stock clients that send an empty "flush" line after each query keep working. Input commands have no acknowledgement: verify with a screenshot. Memory peek/poke commands from upstream still exist in the sysmodule; `swkit` does not expose them.

## Remote reboot

`swkit reboot` (or raw `rebootTo <entry> <list> ...`):
- `entry` = hekate boot entry, 1-based in file order (`[config]` is not an entry); `list` 0 = `bootloader/hekate_ipl.ini`, 1 = `bootloader/ini/*.ini`.
- **Erista**: plain reboot; `entry 0` = whatever hekate autoboots. Other entries only if hekate already autoboots them (the reboot-to-payload route hung the sysmodule on Erista; allowed with `--payload`).
- **Mariko**: writes hekate's RTC reboot reason (entry ≤ 15), verifies it, reboots. Entry required.
- **Kip guard**: on Mariko the entry must have a `kip1=` line containing `kipmatch` (default `hoc`), so it does not come back without your overclock kip. A Mariko entry without any `kip1=` line is refused by this build.
- Confirmed only when the command's connection dies **and** the uptime afterwards is lower than the time since the command.
- **Auto-unlock**: before rebooting, the sysmodule writes `sdmc:/config/switch-autodev-kit/unlock_once`. On the next boot it presses A on the "Press A" start screen (classified by capture size), wakes a dark screen with HOME, stops at HOME or when an app starts, logs to `unlock_once.log`. Assumes the HOME lock ("press the same button three times") is **off**; `swkit reboot` handles that screen once with A×3.
- `swkit reboot` then drives to HOME (A only on `start` frames, R+A on the profile picker, HOME to wake a dark screen), keeps every frame, and writes an ALERT file if HOME with the launch tile is not reached.

| Exit | Meaning |
|---|---|
| 0 | confirmed (and HOME reached) / dry plan printed |
| 10 | kip guard refused |
| 5 | aborted before rebooting |
| 6 | console did not come back |
| 7 | never went down / back but not on HOME (ALERT written) |
| 8 | connection lost without uptime reset (crash / network blip) |

## Safety rules

- Only consoles you own; no online play with this running.
- Never press A blindly on HOME (it launches the selected tile): `swkit` refuses to navigate when the screen is not what it expects.
- One driver per console (leases); an ALERT file blocks input until a human clears it.
- `--dry` before the first reboot and after every hekate change. Keep a manual recovery path (RCM / modchip).
- Writes to system folders need `--force`; only do that for sysmodule updates you built or verified.

## Licence and attribution

Based on [sys-botbase](https://github.com/olliz0r/sys-botbase) by olliz0r and contributors, commit `45b6a6419624ed1a1f34aabc9f37336d5f130e61` (v2.5), GPL-3.0. This whole repository (binary, patch, tools, tests and docs) is licensed under GPL-3.0; see [LICENSE](LICENSE). Corresponding source = upstream commit + `src/sys-botbase-v2.5-lowmem.patch`. hekate boot-config / RTC reboot-reason formats follow hekate's public source.
