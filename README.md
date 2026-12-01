# switch-autodev-kit

Remote control of a Nintendo Switch running custom firmware, for automated homebrew / game development by scripts and AI agents: button input, screenshots, title launch, remote reboot and health checks over Wi-Fi.

It contains:
- a **low-memory sys-botbase build** (fork of [olliz0r/sys-botbase](https://github.com/olliz0r/sys-botbase) v2.5) that stays stable on HOS 22.5 and adds a remote reboot command,
- **PC tools** (Python 3 standard library, PowerShell helpers) with input allowlists, leases and verified reboots,
- **instructions for agents**: [AGENTS.md](AGENTS.md) (rules) and [docs/AUTOMATION_GUIDE.md](docs/AUTOMATION_GUIDE.md) (full setup and dev loop).

> Experimental. Use only on consoles you own. The reboot command writes hekate's RTC reboot reason (Mariko) and relies on your hekate config; always run it with `dry` first.

## Layout

| Path | Content |
|---|---|
| `sd/` | Drop-in SD card files (the sysmodule) |
| `src/` | Patch against upstream + [build instructions](src/BUILD.md) |
| `tools/switch_control.py` | info, screenshot, click / hold / hold-click, sticks, touch |
| `tools/sbreboot.py` | `rebootCaps` / `rebootTo` / `pixelDiag` client with reboot verification |
| `tools/SwitchKit.ps1` | PowerShell: screen classifier, console leases, ALERT files |
| `tools/switch-reboot.ps1` | reboot + bring the console back to HOME + verify |
| `tools/switch-recover.ps1` | restore screenshots when a library applet blocks capture |
| `tools/mock_botbase.py` | fake sys-botbase for offline testing |
| `tests/` | offline tests (`python -m unittest discover -s tests`) |

## Install

Requirements: Atmosphère, hekate (needed for `rebootTo`), the console on the same LAN as the PC.

1. Copy the contents of `sd/` to the root of the SD card. This replaces an existing sys-botbase (`atmosphere/contents/430000000000000B/`). `flags/boot2.flag` starts it at boot.
2. Reboot. It listens on **TCP 6000**, like stock.
3. Check from the PC:
   ```
   set SWITCH_HOST=<console-ip>          (PowerShell: $env:SWITCH_HOST = '<console-ip>')
   python tools/switch_control.py info
   python tools/switch_control.py screenshot --output shot.jpg
   python tools/sbreboot.py caps          # "rebootTo supported, uptime=..." identifies this build
   ```

`getVersion` still answers `2.5`. Identify the build by the SHA-256 of `exefs.nsp`:
`F6D2F64DFE6728706133278EF93E81DF8D8175E269FBC8DA519CB37ADAD6A232` (0.2.0). The code is the build tested on Erista and Mariko/OLED (Atmosphère, HOS 22.5); 0.2.0 only renames the unlock flag folder and has not been re-run on hardware yet.

## Differences from stock sys-botbase 2.5

| Change | Why |
|---|---|
| Heap 4.5 MiB → 2 MiB, `sb_efficiency = 1` (smaller socket buffers) | Stock crashed `am` at boot (OutOfResource) on HOS 22.5 next to other sysmodules (overlay loader, sys-con, MissionControl, status monitor). |
| 0x7D000 B capture buffer reserved once at start; unused worker thread stacks 0x1A000 → 0x8000 B | Stock allocates the buffer on every `pixelPeek` and doesn't check the result; in a fragmented small heap screenshots eventually stop working for good. |
| `pixelPeek` fallback to the regular JPEG screenshot (`capsscCaptureJpegScreenShot`) | The debug capture is sometimes refused (rc 0x668ce). Failures answer `ERR ...` instead of an empty line. |
| `args.c` leak fixed | Stock leaked 32 B per empty line; clients send empty lines as flush fences, so free memory drained over time. |
| Per-client recv/send timeouts (5 s / 20 s) | One stalled client no longer blocks every other client. |
| New command `pixelDiag` | Capture / heap statistics (calls, failures, last result codes, heap usage). |
| New command `rebootCaps` | Capability marker plus console uptime in seconds (used to verify a reboot). |
| New command `rebootTo` | Remote reboot into a hekate entry, see below. |
| Optional one-shot boot unlock (`unlock_once`) | After a `rebootTo` the sysmodule presses A on the "Press A" start screen until HOME appears, then stops. |

### unlock_once
`rebootTo` writes the flag file `sdmc:/config/switch-autodev-kit/unlock_once` before rebooting (`nounlock` skips it). On the next boot the sysmodule deletes the flag first (a crash can never loop it), waits for the HOME process, then classifies the screen by the JPEG size of each capture (dark < 30 KB, start screen 70–100 KB, HOME ≥ 112 KB): HOME click on a dark screen (wakes the display, at most every 8 s), A only on a start-sized frame (max 6), stop at the first HOME frame or when any application runs. Log: `sdmc:/config/switch-autodev-kit/unlock_once.log`. Without the flag the build behaves like stock. It assumes the HOME lock ("press the same button three times") is **off**; with it on, the sysmodule does not unlock and `tools/switch-reboot.ps1` presses A×3 once on that screen. A lock-agnostic unlock is planned for 0.3.0 ([ROADMAP.md](ROADMAP.md)).

## Protocol basics

Plain text over TCP 6000. One command per line, terminated by `\r\n`; replies end with `\n`.
sys-botbase flushes its output only before it parses the next line, so **send an empty line after every query** or the reply may stay buffered. Input commands have no reply and no HID acknowledgement.

```
getVersion            -> 2.5
getTitleID            -> 16 hex digits of the running application (0 / empty = HOME, no game)
pixelPeek             -> current frame as hex-encoded JPEG (1280x720), one line
click A               press + release on the console (also: press A / release A)
setStick LEFT 0 32767 stick position, -32768..32767 (back to centre with 0 0)
touch 640 360         tap at x y (1280x720)
detachController      remove the virtual controller (next input re-attaches it)
rebootCaps            -> rebootTo 1 ... uptime=<s>
pixelDiag             -> pixelDiag reserved=1 ... heap ...
```
Buttons: `A B X Y L R ZL ZR PLUS MINUS LSTICK RSTICK DUP DDOWN DLEFT DRIGHT HOME CAPTURE`.
Upstream also has memory peek/poke commands; the tools here deliberately do not expose them. Full upstream list: `commands.md` in the upstream repo.

## Remote reboot

```
rebootTo <entry> <list> [dry] [nounlock] [payload] [kipmatch=<s>] [hw=erista|mariko]
```
- `entry`: hekate boot entry, 1-based in file order (`[config]` is not an entry). `list`: 0 = `bootloader/hekate_ipl.ini`, 1 = `bootloader/ini/*.ini` (alphabetical; numbering continues across files — confirm with `dry`).
- **Erista**: plain reboot (`spsmShutdown`, then `bpcRebootSystem`). `entry 0` = plain reboot into whatever hekate autoboots. Another entry is allowed only if hekate already autoboots it; otherwise it needs the `bpc:ams` reboot-to-payload route, which hung the sysmodule on Erista and is refused unless you add `payload`.
- **Mariko**: writes hekate's RTC reboot reason (entry ≤ 15) so hekate boots that entry, verifies the write, then reboots. An entry is required.
- **Kip guard**: on Mariko the entry must contain a `kip1=` line containing `kipmatch` (default `hoc`), so the console does not come back without your overclock kip. On Erista the guard only applies if the entry loads a kip. Set `kipmatch` to a substring of your kip's file name. A Mariko entry without any `kip1=` line is always refused by this build.
- `dry` prints the plan (hardware type, guard result, RTC values) without touching anything. **Always run `dry` first.**
- Hardware type is read via `spl`; `hw=` overrides it.

PC client:
```
python tools/sbreboot.py --host <ip> reboot --entry 2 --list 0 --dry
python tools/sbreboot.py --host <ip> reboot --entry 2 --list 0
```
It confirms the reboot by the command's own connection dying **and** the uptime after reconnect being lower than the time since the command.

| Exit | Meaning |
|---|---|
| 0 | reboot confirmed (or `--dry` plan printed) |
| 10 | refused by the kip guard |
| 5 | aborted before rebooting (see printed reason) |
| 6 | console did not come back |
| 7 | console never went down |
| 8 | connection lost but uptime did not reset (sysmodule crash / network blip) |

`tools/switch-reboot.ps1` wraps this and also brings the console to HOME afterwards (see [docs/AUTOMATION_GUIDE.md](docs/AUTOMATION_GUIDE.md#7-remote-reboot)).

## Safety rules

- Only consoles you own. No online play with this running; no memory poke tools are included on purpose.
- Never press A blindly on HOME: it launches the selected tile. Look at a fresh screenshot first.
- One driver per console at a time (leases in `SwitchKit.ps1`). Never override another owner's lease without asking.
- Run `rebootTo ... dry` before the first real reboot and after every hekate config change.
- Keep a way to recover by hand (physical access, RCM jig / modchip) before relying on remote reboots.

## Licence and attribution

Based on [sys-botbase](https://github.com/olliz0r/sys-botbase) by olliz0r and contributors, commit `45b6a6419624ed1a1f34aabc9f37336d5f130e61` (v2.5), licensed under GPL-3.0. This whole repository (binary, patch, tools, tests and docs) is licensed under GPL-3.0; see [LICENSE](LICENSE). Corresponding source = upstream commit + `src/sys-botbase-v2.5-lowmem.patch`. hekate boot-config / RTC reboot-reason formats follow hekate's public source.
