# Automated Switch homebrew development: full guide

Everything an agent or developer needs to build, deploy, run, observe and recover a Switch homebrew app on real hardware without touching the console. [AGENTS.md](../AGENTS.md) has the short rules.

## 1. Architecture

```
PC                                                Switch (Atmosphere + hekate)
──                                                ────────────────────────────
swkit.py ───────────────── TCP 6000 ───────────>  sys-botbase (this build, always running)
                                                    input, capture + screen grid, sysinfo, SD files, reboot
nxlink -s app.nro ──────── TCP 28280 ──────────>  hbmenu NetLoader (receives + starts the NRO)
nxlink stdio server <───── TCP 28771 ───────────  your app's printf (after nxlinkStdio())
```

- **sys-botbase** is the hand and eye: buttons, sticks, touch, screenshots, screen recognition, running title id, SD files, reboot. It is a background sysmodule, so it works on HOME, in hbmenu and inside games.
- **hbmenu + nxlink** deploy and start a freshly built `.nro` over Wi-Fi; `nxlink -s` also receives the app's stdout.
- **swkit** wraps all of it with safety checks and JSON output.

## 2. Console setup (once)

1. Atmosphère (+ hekate for remote reboot), sysMMC or emuMMC. Erista without a modchip: keep `atmosphere/reboot_payload.bin` and `power_menu_reboot_function=payload` (default).
2. Copy `sd/` to the SD root, reboot. `swkit --host <ip> info` must show `"kit": true`.
3. System Settings: Sleep Mode → Auto-Sleep **Never** (sleep drops Wi-Fi); keep the console charging. Fixed IP (router DHCP reservation). Screen Lock ("press the same button three times") can stay on: the unlock presses ZR x3 on it (0.4.6+).
4. Pick one installed game whose HOME tile launches hbmenu via title override (hold R). Keep it on the first tile; put its index in `consoles.json` (`tile`).
5. `swkit --host <ip> setup`: reads the boot setup (hekate entries, NAND, autoboot, reboot payload) and recommends a reboot entry. If the JSON has a `question`, ask the user and rerun with `--entry N [--list L]`; fix anything in `warnings`. Then `setup --save NAME` writes `consoles.json` (`host`, `reboot_entry`, `reboot_list`, `hw`, `tile`; `kipmatch` / `chainok` only when given).
6. Recommended: an access token. Put 8–64 printable characters in a local file, `swkit put token.txt config/nx-autodev/token --force`, reboot, then pass it as `"token"` in consoles.json or `SWITCH_TOKEN`. Memory peek/poke stay off unless you create `config/nx-autodev/allow_memory`. Details: README "Security".

Other sysmodules: this build was made for HOS 22.x next to an overlay loader, sys-con, MissionControl and a status monitor; stock sys-botbase crashed `am` at boot in that combination.

## 3. PC setup

- Python 3.8+, no packages. devkitPro with `switch-dev` (devkitA64, libnx, `nxlink`).
- Environment (all optional):

| Variable | Meaning |
|---|---|
| `SWITCH_HOST` / `SWITCH_PORT` | console address when no `--console` is given |
| `SWITCH_CONSOLE` | default console name from consoles.json |
| `SWITCH_CONSOLES` | path to consoles.json (default: ./consoles.json, ~/.config/nx-autodev/consoles.json) |
| `SWITCH_TOKEN` | access token when the console has `config/nx-autodev/token` (or `--token`, consoles.json `"token"`) |
| `SWITCH_OWNER` | lease owner id (default: Claude Code session id, else user@host) |
| `SWITCH_KIT_STATE` | leases, ALERT files, frames, run folders (default `%LOCALAPPDATA%\nx-autodev` / `~/.local/state/nx-autodev`); point several agents / worktrees at one shared folder |
| `NXLINK` / `DEVKITPRO` | where `swkit run` finds nxlink |

## 4. Observe → act → verify

Inputs have no acknowledgement; only a later observation proves an effect.

```
swkit screen                     {"screen": "home", "tile": 0, "title_id": null, "hash": "...", "ms": 62}
swkit press B
swkit wait --change --timeout 5  waits until the screen hash differs by > 6 bits
swkit shot frame.jpg             full 1280x720 JPEG for a closer look (agents can read it directly)
```

Screen classes (from the 160×90 block-colour grid). `home`, `start` and `dialog` use layout rules measured with Basic White and Basic Black; the sysmodule uses the same rules (`screenClass`, auto-unlock). The others were measured on the light theme only:

| Class | Meaning |
|---|---|
| `home` (+`tile`) | HOME menu; `tile` = index of the selected game tile (cyan outline), or null |
| `hbmenu` | homebrew menu |
| `dialog` | dimmed screen with a box: NetLoader, close-software prompt, Sleep prompt, error dialogs |
| `start` | "Press A" lock screen after boot / wake |
| `lock3` | Screen Lock: "press the same button three times" (measured on a Mariko, Basic White and Basic Black; the sysmodule detects it too) |
| `picker` | "Who is using the software?" (both themes; the sysmodule detects it too) |
| `error` | "The software was closed because an error occurred." (black in both themes, cyan OK button); A closes it |
| `dark` | black / very dark (display off, loading) |
| `other` | a game / your app / anything else |

For your own app's screens use `grid`, `pixel`, `hash` and `wait --hash H --max-dist N` against reference hashes you record once.

Timing (Erista, Wi-Fi): command 10 ms, `screen` ~60 ms, `shot` ~65 ms. With stock sys-botbase: ~100 ms per command and the grid is decoded on the PC (~90 ms extra).

## 5. Build → deploy → run

1. Build (`make` → `app.nro`); call `nxlinkStdio()` after `socketInitializeDefault()` so `printf` reaches the PC.
2. `swkit run app.nro [args] --shot-every 10 --timeout 300`:
   - checks the screen: hbmenu → use it; HOME with the launch tile selected → `launchTile` on the console (0.4.1+: tile verified, R held, A, A on the picker) or `R`+`A` from the PC on older builds (title override, full memory), waits for hbmenu, handles the profile picker with R+A; anything else → exit 5 (no blind navigation). `--close` closes a running title first (verified dialog).
   - `Y` → NetLoader dialog verified → `nxlink -a <ip> -s app.nro args...`.
   - writes `stdio.log` + timed screenshots to the run folder; stops when nxlink exits or at `--timeout` (`--timeout-ok` for long runs).
3. Watch / drive the app with `screen`, `press`, `stick`, `touch`, `wait`, or a fixed sequence with `swkit macro play`.
4. Your app exits itself, or `swkit close`.
5. If it crashed: the run result has `crash` (report file, exception, symbolized `backtrace`), exit 1; the crash dialog is closed.

Run options for longer work: `--perf-every 1` (perf.csv with clocks / temps / battery; overhead measured within noise, README "Telemetry"), `--reboot-after N` (reboot first when N+ launches since boot), `--console a,b` (same run on several consoles, one combined JSON).

Notes:
- Port 28771 (nxlink stdio) is fixed in libnx, so `swkit run` uses one shared PC-wide listener (`tools/nxmux.py`, `--stdio mux`, default). It routes each console's output by IP into that run's `stdio.log`; nxlink's own output goes to `nxlink.log` (its "Only one usage of each socket address" line is expected there). The run ends when the app closes its stdio connection, or at `--timeout`. `mux_note` in the result = the port was held by another program (e.g. an old-style `nxlink -s`), so output was not captured. Windows firewall: allow Python inbound (private network).
- Homebrew in application mode gets cores 0-2; core 3 is shared with the system (multi-second stalls possible).
- Assets / configs: `swkit sync build/sd switch/myapp` uploads only changed files (SHA-256 compared on the console; 7–9 MB/s for what does change); single files with `swkit put local switch/myapp/`; logs back with `swkit get`.

## 6. Crashes and stuck states

| Symptom | Action |
|---|---|
| `info` fails | console asleep / off / Wi-Fi down: wait; persistent → human |
| `info` ok, `shot` fails ("pixelPeek returned no JPEG") | `swkit recover` (PLUS, B, B, HOME; HOME only if a title runs) |
| `error` after your app vanished ("The software was closed...") | `swkit run` handles it (report fetched + symbolized, dialog closed); otherwise `swkit crashes --fetch crash/`, `swkit symbolize REPORT --elf app.elf`, `swkit wake` |
| `dark` (asleep / display off) | `swkit wake [--unlock]` |
| Atmosphère fatal screen (`dark`/`other`, red text) | not recoverable remotely: human |
| R+A launches hang after many launches since boot (~80-180 on HOS 22.x) | `swkit reboot` |
| `swkit reboot` exit 6 / 7 / 11 / ALERT | human |
| exit 9 (unreachable) | console asleep / off / Wi-Fi down; persistent → human |

`swkit doctor` checks everything that breaks unattended use in one go; `swkit sysinfo` shows heap / temperature / battery / launches; `swkit perf` logs clocks / temperatures / battery current; `swkit bench` measures latency.

## 7. Remote reboot

1. `swkit reboot --dry` (with `--entry/--list/--kipmatch` or consoles.json values): read `GUARD ok` and the plan.
2. `swkit reboot`: refuses if a title runs (`--allow-title` for hbmenu), sends `rebootTo`, confirms by connection loss + uptime reset, then drives to HOME:
   - the sysmodule's auto-unlock presses ZR on the start screen (any button unlocks; ZR is ignored on HOME and in dialogs); the script waits for it, presses ZR itself only on `start` frames after 8 s, ZR×3 once on `lock3`, R+A on `picker`, HOME on `dark` (after 25 s, every 20 s, max 5),
   - success = HOME with the launch tile selected (`--any-home` accepts any tile; the tile highlight gets 6 s to appear); otherwise ALERT + exit 11. Frames are kept in `<state>/frames/`. `--no-script-presses` leaves the unlock to the sysmodule (black → HOME click, start → ZR, HOME → done; 12–16 s after qlaunch).
3. Entry 0 (default) = plain reboot: the console boots the way it booted (hekate autoboot, or Atmosphère directly). Mariko with an entry N reboots plainly when N is the autoboot entry, otherwise it writes hekate's RTC reboot reason; Erista always lands on the autoboot entry.
4. Guards on the console (exit 10 when refused): the target must boot the running NAND (emuMMC/sysMMC; `--nand-any` overrides), `stock=1` entries are refused, Erista needs a working reboot chain (reboot payload + `power_menu_reboot_function=payload` + hekate autoboot; `--chain-ok` for modchip boots). `kipmatch` is opt-in: e.g. on an overclocked console set it to the OC kip name so a reboot never lands in an entry without it.

## 8. Several agents and consoles

- No limit on the number of consoles: each one is an independent IP with its own sysmodule, lease and ALERT file. Per console: at most 3 open connections. Per PC: one stdio listener on port 28771, shared by every session through nxmux, so one agent session per console can `swkit run` in parallel and each gets only its own console's output.
- One lease per console (`swkit lease take|release|show`); input commands refuse when another owner holds an active lease (exit 3). Leases expire (default 30 min).
- `run`, `reboot`, `install-sysmodule` take the lease themselves and afterwards restore your own longer lease (or release it).
- The sysmodule serves at most 3 connections; a 4th drops the least recently active one, and idle connections are dropped after 10 min. A client must close its socket on EOF, or the slot stays allocated on the console.
- ALERT file per console: input refused until `swkit alert --clear` (humans).
- Share `SWITCH_KIT_STATE` between agents on one PC so they see each other's leases.

## 9. Updating the sysmodule

`swkit install-sysmodule path/to/exefs.nsp --reboot` uploads it over the running one (atomic write + read-back SHA-256), then reboots and verifies HOME. Needs a kit build already running; otherwise copy `sd/` by hand once.

## 10. Offline testing

`python tools/mock_botbase.py --port 16000 [--stock] [--jpeg frame.jpg] [--sd folder]` emulates the sysmodule (or stock with `--stock`). Point swkit at it: `--host 127.0.0.1 --port 16000`. `python -m unittest discover -s tests` runs the suite (decoder vs ffmpeg references, classifier, full CLI against both mock modes).

## 11. Session checklist

1. `swkit doctor` (first session on a console) / `swkit info`: reachable, `alert` false, lease free → `swkit lease take --tag <run>`.
2. `swkit screen`: where is it?
3. Get to HOME with the launch tile selected (`swkit close` if a title runs).
4. `swkit run app.nro --shot-every 10`.
5. Observe / act / verify; `swkit crashes` after a crash.
6. App exits or `swkit close`.
7. Many launches or odd behaviour → `swkit reboot`.
8. `swkit lease release`; keep the run folder.
