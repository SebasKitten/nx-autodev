# Automated Switch homebrew development: full guide

Everything an agent or developer needs to build, deploy, run, observe and recover a Switch homebrew app without touching the console. Read [AGENTS.md](../AGENTS.md) for the short rules; this file explains how it all fits together.

## 1. Architecture

```
PC (agent)                                       Switch (Atmosphère + hekate)
──────────                                       ────────────────────────────
switch_control.py / sbreboot.py ── TCP 6000 ──>  sys-botbase (sysmodule, always running)
                                                   virtual controller, screen capture, reboot
nxlink -s app.nro ─────────────── TCP 28280 ──>  hbmenu NetLoader (receives + starts the NRO)
nxlink stdio server <──────────── TCP 28771 ───  your app's printf (when it calls nxlinkStdio())
FTP client ────────────────────── TCP 5000 ───>  ftpd / sys-ftpd (optional: assets, logs, configs)
```

- **sys-botbase** is the remote hand and eye: it presses buttons, reads the running title id and returns screenshots. It runs as a background sysmodule, so it works on HOME, in hbmenu and inside games.
- **hbmenu + nxlink** is the deploy path: the PC sends a freshly built `.nro` over Wi-Fi and hbmenu starts it.
- **nxlink's stdio server** receives your app's `printf` output live (your app calls `nxlinkStdio()` at startup).
- **FTP** (optional) moves larger files (assets, saved logs) to and from the SD card.

## 2. One-time console setup

1. Atmosphère + hekate (hekate is required for `rebootTo`). Note your hekate entries in `bootloader/hekate_ipl.ini`.
2. Copy `sd/` from this repo to the SD root (sysmodule + `boot2.flag`).
3. hbmenu (ships with Atmosphère as `sdmc:/hbmenu.nro`).
4. System Settings:
   - Sleep Mode → Auto-Sleep: **Never** (a sleeping console drops Wi-Fi; sys-botbase becomes unreachable). Keep it docked or charging.
   - Give the console a fixed IP (DHCP reservation in your router). Put it in `SWITCH_HOST`.
   - Pick one installed game whose HOME tile you will always use to launch hbmenu in application mode (section 5). Keep it as the first tile if possible.
5. Optional: an FTP server homebrew if you need file transfer outside your app.
6. Verify: `python tools/switch_control.py info` and `python tools/switch_control.py screenshot --output test.jpg`.

Other sysmodules: this build was made for HOS 22.5 with an overlay loader, sys-con, MissionControl and a status monitor running at the same time. Stock sys-botbase crashed `am` at boot in that combination; if you see `am` crashes, remove sysmodules one by one.

## 3. PC setup

- Python 3.8+ (no packages needed). Windows: `py -3`; Linux/macOS: `python3`.
- devkitPro with `switch-dev` (devkitA64, libnx, `nxlink`, `elf2nro`, `nacptool`).
- PowerShell 5.1+ for the `.ps1` helpers (Windows; PowerShell 7 elsewhere works except the `System.Drawing` classifier, which is Windows-only).
- Environment:

| Variable | Used by | Meaning |
|---|---|---|
| `SWITCH_HOST` | all tools | console IP / hostname |
| `SWITCH_PORT` | Python tools | sys-botbase port (default 6000) |
| `SWITCH_LOG` | switch_control.py | JSONL audit log of every action (optional) |
| `SWITCH_NAME` | SwitchKit.ps1 | console name for leases / alerts (default: host) |
| `SWITCH_OWNER` | SwitchKit.ps1 | lease owner id (default: Claude Code session id, else `manual-<pid>`) |
| `SWITCH_KIT_STATE` | SwitchKit.ps1 | folder for leases, alerts, reboot frames (default `%LOCALAPPDATA%\switch-automation-kit`); point it at a shared folder if several agents/worktrees share consoles |

## 4. The control loop: observe → act → verify

Input commands have **no acknowledgement**. The only proof that something happened is a later observation.

```
python tools/switch_control.py info                         # who is in front? title_id null = HOME / hbmenu / no game
python tools/switch_control.py screenshot --output s1.jpg   # look
python tools/switch_control.py click A                      # act (one step)
python tools/switch_control.py screenshot --output s2.jpg   # verify the change
```

Tool output is one JSON line; `"ok": true` means sys-botbase processed the command, not that the game reacted.

Useful actions:
- `hold B --duration-ms 500`, `hold-click R A --duration-ms 2000` (hold R, click A, keep R held, release).
- `stick LEFT 0 32767 --duration-ms 1000` (always re-centred afterwards, also on errors).
- `touch 640 360`, `touchdraw x1 y1 x2 y2 ...` (1280×720 coordinates).
- `--dry-run` prints the command plan without connecting.

Screenshots are 1280×720 JPEG (handheld and docked). A screenshot round trip takes ~0.5–2 s over Wi-Fi; do not poll faster than every ~2 s.

PowerShell: `. .\tools\SwitchKit.ps1` then `Invoke-SwitchControl info`, `Get-SwitchScreen shot.jpg` (`hbmenu|picker|home|dark|other`), `Get-HomeState shot.jpg -TileIndex 0` (`start|ctrlreg|home-selected|home-unselected|other`). The pixel rules assume the default light HOME theme at 1280×720; check them on a few of your own frames before trusting them.

## 5. Build → deploy → run

1. **Build** your app with devkitPro (`make` → `app.nro`). Call `nxlinkStdio()` early (after `socketInitializeDefault()`) so `printf` reaches the PC.
2. **Get hbmenu in application mode** (full memory, needed for most games/engines):
   - Precondition: HOME menu with your chosen game tile selected (check with a screenshot; `Get-HomeState` → `home-selected`).
   - `python tools/switch_control.py hold-click R A --duration-ms 2000` → Atmosphère's title override opens hbmenu instead of the game.
   - If the profile picker appears ("Who is using the software?"), repeat `hold-click R A` on it (A alone would start the real game).
   - Verify: `Get-SwitchScreen` → `hbmenu`, `info` shows the game's title id (hbmenu runs in its place).
   - Applet mode (hbmenu from the album) also works for small apps but has far less memory.
3. **Start the NetLoader**: in hbmenu press `Y` (`click Y`). It waits for nxlink.
4. **Send and run**: `nxlink -a <console-ip> -s app.nro [args...]`. `-s` keeps nxlink running as the stdio server; redirect its output to a log file per run. Arguments after the NRO reach your app's `argv`.
5. **Observe**: tail the nxlink log, take screenshots on a timer, drive input with `switch_control.py`.
6. **Exit / close**: preferably your app exits itself (returning from `main` goes back to hbmenu / HOME). Otherwise `click HOME`, then `click X` on the HOME tile ("Close software?"), screenshot, then `click A` only after you have seen the close dialog.

Notes:
- Port 28771 (nxlink stdio) is fixed: only one `nxlink -s` server per PC at a time. To run two consoles in parallel, run one listener and route by source IP, or log to the SD card / your own TCP socket instead.
- If nxlink prints "Connection failed", the NetLoader is not waiting (hbmenu not in front, or `Y` not pressed). Re-check with a screenshot and retry once.
- Without `-s` the NRO still uploads; you just get no stdio.
- Homebrew in application mode gets cores 0–2; core 3 is shared with the system and threads there can stall for seconds. Put only deferrable work on it.

## 6. Crashes and stuck states

| Symptom | What it is | Action |
|---|---|---|
| `info` fails, ping fails | console asleep / off / Wi-Fi down | wait; if it persists a human must wake it |
| `info` ok, screenshot fails with "pixelPeek returned no JPEG" | a library applet (hbmenu, album, picker) is in front | `tools/switch-recover.ps1` (PLUS, B, B, HOME; HOME only if a game runs) |
| "The software was closed because an error occurred" | app crash dialog (Atmosphère crash report saved in `sdmc:/atmosphere/crash_reports/`) | screenshot to confirm, then `click A` |
| Atmosphère fatal error screen | system-level crash | not recoverable remotely; needs a human (power button) |
| Launches via R+A start failing / hang after many launches | applet manager leak observed on HOS 22.x after roughly 80–180 title-override launches since boot | count your launches; reboot (`switch-reboot.ps1`) before the count gets high |
| Screen black after a reboot | "Press A" start screen timed out, display off | `switch-reboot.ps1` handles it (HOME to wake); by hand: `click HOME`, screenshot |

Use `python tools/sbreboot.py diag` to check capture/heap health of the sysmodule (`malloc_fail`, `rc_fail`, `fb_fail` counters).

## 7. Remote reboot

Why: clears leaks (see table above), recovers stuck states, applies new sysmodules / configs.

1. Find your hekate entry: entries are 1-based in file order in `bootloader/hekate_ipl.ini` (`list 0`) or in `bootloader/ini/*.ini` (`list 1`).
2. Dry run: `python tools/sbreboot.py reboot --entry <n> --list <l> --dry` (add `--kipmatch <kip-name-part>` if your OC kip is not named `hoc...`). Read the plan: hardware type, `GUARD ok`, RTC values.
3. Reboot with recovery: `powershell -File tools/switch-reboot.ps1 -SwitchHost <ip> -Entry <n> -List <l> [-KipMatch x] [-TileIndex 0]`. It:
   - takes the lease, refuses if a game runs,
   - sends `rebootTo` (the sysmodule arms the one-shot unlock unless `-NoUnlock`),
   - confirms the reboot by connection loss + uptime reset,
   - waits for sys-botbase, then screenshots every ~3 s: A only on `start` frames (after giving the sysmodule's own unlock 8 s), one A×3 cycle on the controller-registration screen, `hold-click R A` on the profile picker, HOME to wake a dark screen,
   - exits 0 when HOME is shown with tile `TileIndex` selected (or any HOME with `-AnyHome`); otherwise writes an `ALERT_<console>.txt` and exits 7. Every frame is kept, named by its class.
4. Erista specifics: `-Entry 0` = plain reboot into hekate's autoboot. Rebooting into a different entry needs the reboot-to-payload route, which hung the sysmodule on Erista; it is refused unless `-Payload`.
5. Mariko specifics: an entry (≤ 15) is required; the entry must load a kip matching `kipmatch`.

## 8. Multiple agents and consoles

- One lease per console (`Enter-SwitchLease` / `Exit-SwitchLease` / `Show-SwitchLease`). Every script that sends input takes one; it refuses when another owner holds an active lease. Leases expire (default 30 min) so a crashed agent does not block forever.
- An `ALERT_<console>.txt` in the state folder means a previous recovery failed: do not use that console until a human clears it.
- One booking agent per console run; report results to whoever booked it.
- Give every run a unique tag and its own log folder (nxlink log, screenshots, JSONL action log). Never reuse a log file across runs.

## 9. Offline testing

`python tools/mock_botbase.py --port 16000` starts a fake sysmodule on localhost (answers getVersion / getTitleID / pixelPeek / rebootCaps / pixelDiag / `rebootTo ... dry`). Point the tools at it with `SWITCH_HOST=127.0.0.1 SWITCH_PORT=16000` to test scripts and agent logic without a console. `python -m unittest discover -s tests` runs the tool tests against it.

## 10. Checklist for a new automation session

1. `SWITCH_HOST` set; `info` answers; no `ALERT_*` file; lease free → take it.
2. Screenshot: where is the console? (HOME / hbmenu / game / picker / dark).
3. Get to HOME with the launch tile selected (close a running title deliberately, never blindly).
4. Build → `hold-click R A` → `Y` → `nxlink -s` with a per-run log.
5. Observe (log + screenshots), act, verify each step.
6. App exits (or close it), back to HOME.
7. If the launch count is high or things got weird: reboot with `switch-reboot.ps1`.
8. Release the lease; keep logs and frames with the run tag.
