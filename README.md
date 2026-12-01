# nx-autodev

Remote control of a Nintendo Switch running custom firmware, for homebrew / game development on real hardware by scripts and AI agents: input, screenshots, screen recognition, app launch, SD file transfer, remote reboot and health checks over Wi-Fi.

- **Sysmodule**: a fork of [olliz0r/sys-botbase](https://github.com/olliz0r/sys-botbase) v2.5 that stays stable on HOS 22.x, answers in ~10 ms, recognises screens on the console, transfers files and reboots remotely.
- **`swkit`**: one Python CLI (standard library only, Windows / Linux / macOS) with JSON output, input safety, console leases and verified reboots. Works with stock sys-botbase too (fewer features).
- **Agent docs**: [AGENTS.md](AGENTS.md) (rules) and [docs/AUTOMATION_GUIDE.md](docs/AUTOMATION_GUIDE.md) (setup and dev loop).

> Called **switch-autodev-kit** before 0.4.0 (repository, SD folder `config/switch-autodev-kit/`, PC state folder). Updating from 0.3.x migrates by itself; see [CHANGELOG](CHANGELOG.md).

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
3. Optional: copy `consoles.example.json` to `consoles.json` (git-ignored) and use `--console NAME` (or set `SWITCH_HOST`).
4. Recommended: set an access token (see [Security](#security)).

Later updates can be installed remotely: `swkit install-sysmodule sd/atmosphere/contents/430000000000000B/exefs.nsp --reboot`.

Build `0.4.1`: `exefs.nsp` SHA-256 `51E0BF4587CC542D39B69BCFA7921B2033E5B5084ADC7A5B2D57D9B141FAD9B4`. Tested on Erista (HOS 22.5.0, Atmosphère 1.12.2) with the Basic White and Basic Black themes; earlier builds also on Mariko/OLED.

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
swkit launch [--tile N] [--no-override]      start the HOME tile from the console (0.4.1+): HOME + tile verified, R held, picker -> hbmenu
swkit close                                  close the running title (verifies the close dialog before A)
swkit ls DIR | get REMOTE LOCAL [--force] | put LOCAL REMOTE [--force] | rm REMOTE | crashes [--fetch DIR]
swkit sync LOCAL_DIR SD_DIR [--dry] [--size-only]   upload only changed files (SHA-256 compared on the console)
swkit reboot [--entry N --list L] [--dry]    rebootTo, verify by uptime, auto-unlock, back to HOME
swkit recover                                fix "screenshot returns nothing" (library applet in front)
swkit lease take|release|show | alert [--clear] | bench | install-sysmodule NSP
global: --console NAME | --host IP [--port P] | --token T ($SWITCH_TOKEN, consoles.json "token")
```

Every command prints one JSON object. Exit codes: 0 ok, 1 error, 2 usage, 3 busy (lease / ALERT), 4 timeout, 5 refused (auth, protected path, unexpected screen), 9 console unreachable, 11 back after a reboot but not on HOME with the launch tile; `reboot` adds the codes below.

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
| New: `fileList`, `fileGet`, `filePut`, `fileHash`, `fileDel` | SD access without FTP (`filePut` writes `<path>.tmp` and swaps it in via `<path>.bak`, so the target is never missing; receive and SD write overlap; protected paths need `force`, see [Security](#security)). |
| Framing hardening | Lines over 22 KB, a malformed `filePut` size or an incomplete upload close the connection, so upload bytes are never run as commands. Paths with empty or `.` components are refused. |
| New: `rebootCaps`, `rebootTo`, one-shot auto-unlock | Remote reboot into a hekate entry and back to HOME without touching the console. |
| New: `launchTile` | Starts HOME tile N on the console: a fresh frame must show HOME with tile N selected (else no input), R is held (Atmosphère title override → hbmenu in application mode, full memory), A, A again on the profile picker, R released once the process exists. HOS 18+ has no `ns` launch call usable by a sysmodule (`ns:dev` LaunchApplication* ended at 17.0.1), so this is the HOME-menu route, done on the console. |
| New: `screenClass`, theme-independent unlock | Start / HOME / dialog / black recognised from screen layout on the console, for Basic White and Basic Black. |
| Optional token, memory commands off by default, protected paths | See [Security](#security). |
| Client handling | `TCP_NODELAY`; at most 3 clients (the least recently active one is dropped for a 4th); clients idle for 10 min are dropped; buttons and sticks held by a client are released when it disconnects; `clickSeq`'s `done` goes only to the client that sent it. |

Free heap: `heap_used` ~1.24 MB of the 2 MiB, stable (no growth over 150 mixed commands). `heap_free` counts only free space inside the malloc arena, so it varies between boots (30–60 KB) without meaning a leak.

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
rebootCaps                 -> "rebootTo 1 ... uptime=<s> kit=<version> auth=0|1 memory=0|1"
rebootTo E L [dry] [nounlock] [payload] [kipmatch=S] [hw=erista|mariko]
screenClass                -> "CLASS black|start|home|dialog|picker|other tile=<n|-1>"
launchTile N [R|none]      -> "OK pid=.. title=.. ms=.. override=0|1 picker=n" | "ERR ...; no input sent"
auth TOKEN                 -> "OK" | "OK no token" | "ERR auth (connection closed)"
fileList DIR force / fileGet PATH force   (read-protected folders, see Security)
```
Stock clients that send an empty "flush" line after each query keep working. Input commands have no acknowledgement: verify with a screenshot. `getTitleID` (upstream) attaches a debugger to the running application for a moment; `swkit` reads the title from `sysinfo` instead.

Limits measured on HOS 22.5 (`sb_efficiency = 1`): the socket pool holds about 6 sockets. A socket the sysmodule dropped stays allocated until the PC closes its end, so clients must close a connection when they read EOF / reset (`swkit` does). Opening many connections in a burst while old ones stay open gets the extra connects reset; the listener survives and the next connect works.

## Security

Without a token the service is open to the LAN. Since 0.3.3, all on the SD card in `sdmc:/config/nx-autodev/` (before 0.4.0: `config/switch-autodev-kit/`; 0.4.0 moves `token` and `allow_memory` from there at boot and still accepts an unlock flag written there by an older build):
- **`token`** (first line, 8–64 printable characters): every client must send `auth <token>` first; everything except `getVersion` answers `ERR auth required` until then, and a wrong token closes the connection. `swkit` sends it from `--token`, `$SWITCH_TOKEN` or the console's `"token"` in `consoles.json`. Read at boot: `swkit put token.txt config/nx-autodev/token --force`, then reboot. The token travels in plain text: it keeps other LAN users and stray scripts out, it is not encryption.
- **`allow_memory`** (empty file): enables upstream's `peek*` / `poke*` / `pointer*` / `freeze*` commands (and their freeze thread). Without it they answer `ERR memory commands disabled`.
- **Write-protected** (`filePut` / `fileDel` need `force`): `atmosphere/`, `bootloader/`, `Nintendo/`, `emummc/`, `config/nx-autodev/`, `payload.bin`, `boot.dat`, `boot.ini`, `exosphere.ini`, `hbmenu.nro`.
- **Read-protected** (`fileList` / `fileGet` need `force`, `fileHash` answers `-`): `Nintendo/`, `emummc/`, `backup/`, `config/nx-autodev/`.

Use it on a trusted network either way; there is no TLS.

## Remote reboot

`swkit reboot` (or raw `rebootTo <entry> <list> ...`):
- `entry` = hekate boot entry, 1-based in file order (`[config]` is not an entry); `list` 0 = `bootloader/hekate_ipl.ini`, 1 = `bootloader/ini/*.ini`.
- **Erista**: plain reboot; `entry 0` = whatever hekate autoboots. Other entries only if hekate already autoboots them (the reboot-to-payload route hung the sysmodule on Erista; allowed with `--payload`).
- **Mariko**: writes hekate's RTC reboot reason (entry ≤ 15), verifies it, reboots. Entry required.
- **Kip guard**: on Mariko the entry must have a `kip1=` line containing `kipmatch` (default `hoc`), so it does not come back without your overclock kip. A Mariko entry without any `kip1=` line is refused by this build.
- Confirmed only when the command's connection dies **and** the uptime afterwards is lower than the time since the command.
- **Auto-unlock**: before rebooting, the sysmodule writes `sdmc:/config/nx-autodev/unlock_once`. On the next boot it waits for qlaunch, then every 2 s classifies the screen from its layout (`screenClass`, same rules for Basic White and Basic Black): black (asleep after boot) → a HOME click to wake, at most every 8 s; start ("Press A") → **ZR** (`rebootTo` allows 3; any button unlocks, and ZR does nothing on HOME or in dialogs, so a misread frame cannot launch a tile or confirm a prompt); HOME → done. It also stops when an application starts, after 3 unknown frames following an A, or after 200 s, and logs every class change to `unlock_once.log`. Dialogs (e.g. the Sleep prompt) are never pressed: 0.3.2 classified by JPEG size and could confirm Sleep Mode. Assumes the HOME lock ("press the same button three times") is **off**; `swkit reboot` handles that screen once with ZR×3.
- Typical log: `class black` → HOME click → `class start` → ZR → `class home`, 12–16 s after qlaunch.
- `swkit reboot` then drives to HOME (ZR only on `start` frames, R+A on the profile picker, HOME to wake a dark screen), keeps every frame, and writes an ALERT file if HOME with the launch tile is not reached. `--no-script-presses` leaves everything to the sysmodule.

| Exit | Meaning |
|---|---|
| 0 | confirmed (and HOME reached) / dry plan printed |
| 10 | kip guard refused |
| 5 | aborted before rebooting |
| 6 | console did not come back |
| 7 | never went down |
| 8 | connection lost without uptime reset (crash / network blip) |
| 11 | back, but not on HOME with the launch tile (ALERT written) |

## Safety rules

- Only consoles you own; no online play with this running.
- Never press A blindly on HOME (it launches the selected tile): `swkit` refuses to navigate when the screen is not what it expects.
- One driver per console (leases); an ALERT file blocks input until a human clears it.
- `--dry` before the first reboot and after every hekate change. Keep a manual recovery path (RCM / modchip).
- Writes to system folders need `--force`; only do that for sysmodule updates you built or verified.

## Licence and attribution

Based on [sys-botbase](https://github.com/olliz0r/sys-botbase) by olliz0r and contributors, commit `45b6a6419624ed1a1f34aabc9f37336d5f130e61` (v2.5), GPL-3.0. This whole repository (binary, patch, tools, tests and docs) is licensed under GPL-3.0; see [LICENSE](LICENSE). Corresponding source = upstream commit + `src/sys-botbase-v2.5-lowmem.patch`. hekate boot-config / RTC reboot-reason formats follow hekate's public source.
