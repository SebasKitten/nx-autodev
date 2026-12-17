# Changelog

## 0.9.0 (2026-12-17)
- Source layout: the sysmodule source is now vendored in `sysmodule/` instead of shipped as `src/nx-autodev.patch`. Commit "Import sys-botbase 45b6a64 (olliz0r, GPLv3) unchanged" holds upstream byte for byte (no Atmosphere-libs submodule); the nx-autodev changes are normal commits on top, so `git diff` against the import shows exactly our work. Build: devkitPro `switch-dev`, then `cd sysmodule && make` (`src/BUILD.md`).
- NOTICE: based on olliz0r/sys-botbase @ 45b6a64, GPLv3; nx-autodev is a separate program, not a replacement for or an update of sys-botbase. Upstream copyright headers and LICENSE kept.
- No functional change: `.text`, `.rodata`, `.data` and NPDM of the build are identical to 0.8.10 (only the version string and the GNU build-id note differ).
- Repository history was rewritten on 2026-12-17 (author metadata only, trees unchanged): re-clone instead of pulling.

## 0.8.10 (2026-12-16; OLED: abandon VALID, audio VALID, hbmenu fix VALID)
- Fix: a grc:d audio Transfer that never returns no longer leaves the reader stuck until the title exits (`stuck=1`). The reader uses its own grc:d session and sends Transfer as an async request (`svcSendAsyncRequestWithUserBuffer`), waiting in 100 ms slices; on stop it closes the event and the session handle (not `serviceClose`, whose sync close request queues behind the pending Transfer) and the next stream opens a fresh session. Each abandon retires its packet / message buffers until reboot (the server may still write them); after 4 abandons in one boot audio is refused ("reboot"). `AUDIO END` and `GRCPROBE` report `abandoned=` and `gen=` (abandons this boot); swkit `abandoned`, `grcd_gen` / `gen`.
- `grcprobe audio --force` (test): skips the title / NACP checks; on HOME the Transfer blocks and is abandoned. `--begin-none` (test): never calls Begin.
- Measured on the OLED (HOS 22.5): forced probe on HOME → pkts 0, stuck 0, abandoned 1, reply 3 s; twice in one boot → gen 2; audio after each: ok, 0 drops. Without Begin, Transfer now fails fast (2212-0500) instead of blocking.
- hbmenu false positive (0.8.6 fix) verified on hardware: 7 hood ↔ chase camera switches in BeamNG, every frame `other`. The image classifier alone still reads the hood view as `dialog`; console state overrides it (`screen` = `other`, `image_screen` = `dialog`).
- Measured (0.8.9 diagnostics, OLED): with the title on 4 cores audio drops 22 % (sends up to 2.1 s, 0 Wi-Fi bars); same title on 3 cores 0 %. The cause is core-3 load, not the title's muted phase.
- mock: numeric version compares (0.8.10 > 0.8.9).

## 0.8.9 (2026-12-16; OLED audio gate VALID with the title off core 3)
- Measured cause of the 0.8.5-0.8.8 audio drops: the title's core-3 load starves the console's Wi-Fi / socket services (send stalls up to 1.8 s, nifm 0 bars). With the title on 3 cores: 0 drops, sends ≤ 6 ms. README gate updated.
- Audio drop diagnostics: `AUDIO END` adds send_max_ms / send_slow (sends > 100 ms) / send_ms / full_ms (first full ring) / gaps / tl; then `AUDIO TL` (per second: drops, ring KB, longest send ms, Wi-Fi bars 0-3 from nifm, -1 = n/a; nifm exposes no RSSI or link rate) and `AUDIO GAPS` (kept-stream byte offset:length of each dropped run), ending with `AUDIO DONE`.
- swkit `audio`: `gaps` ([t_s in the WAV, s dropped]) for skipping spliced regions, `recv_gaps` (PC side, > 100 ms without a chunk), `t_local`, and `<wav>.meta.json` with the timeline; `--raw` makes the receiver only write `<out>.raw` and builds the WAV afterwards.

## 0.8.8 (2026-12-16; OLED: drops 5.1 % with perf, 7.2 % alone, ring full)
- OLED 0.8.7: audio alone 0 drops (ring_hi 90 KB); with perf polling in parallel 8/3808 drops, ring_hi at the 256 KB cap. Sender priority 0x28 (above the main loop that serves perf); ring 384 KB (2.0 s).
- swkit `audio --preroll auto[:S]` (new default; S = max wait, 20): drops leading silence until the first sound, then keeps `--seconds`. 0.8.7's fixed 6 s pre-roll missed an 11.6 s silent start. `preroll_s` = silence dropped.
- swkit: a reset while the kit refuses a client over its cap counts as "busy" and is retried (was a flaky test: WinError 10053).

## 0.8.7 (2026-12-16; OLED: drops 0 alone, 0.2 % with perf in parallel)
- Fix (likely cause of audio drops): the stream sender ran on the reader's core and priority (default core 2 = a game core, priority 63 = lowest), so a busy game starved it and the ring overflowed (OLED: 0.8.5 39 %, 0.8.6 14 % with the 128 KiB send buffer applied). The sender now runs on core 3 at 0x2C; swkit's default reader priority is 44. `AUDIO END` reports `ring_hi=` (ring high-water bytes).
- swkit `audio --preroll S` (default 6): records S extra seconds and discards them; grc:d sometimes starts silent (first sound 4.77 s on the OLED with 0.8.6, 0 s with 0.8.5). Reports `preroll_s`, `preroll_first_sound_s`. `clip --audio` does not pre-roll.

## 0.8.6 (2026-12-16, not yet device-tested)
- Fix: audio streams dropped packets under load (OLED 0.8.5: 1812 of 4644, 39 %; the 60 s WAV took 100 s and is spliced). Likely cause (0.8.4 with 32 KiB had 0 drops; not yet re-measured): 0.8.5 cut the initial TCP send buffer to 16 KiB for every socket. The audio socket now sets its own 128 KiB send buffer, and the reader ring is 256 KiB (1.36 s; was 0.68 s). The `AUDIO` header reports `sndbuf=` and `ring=`.
- swkit `audio`: `drop_pct`, and `sndbuf` when the kit reports it.
- swkit `screen`: hbmenu also needs its uniform background above the app grid. A blue car bonnet under hood / driver cam filled the bottom row and read as hbmenu (38 of 41 frames, 2026-12-11). Real OLED hbmenu grid added as a test fixture; the hood-cam case is a synthetic test (no real hood-cam frame yet), the dark-theme hbmenu is not re-measured.

## 0.8.5 (2026-12-16; 8 clients and ERR busy work on the OLED, audio drops 39 %)
- Client cap 3 -> 8: the initial TCP buffers are now 16+16 KiB (were 32+64) in the same 512 KiB bsd pool; they still grow on demand.
- Over the cap the sysmodule drops only a client idle for 30 s or more. If all clients were active, the newcomer gets `ERR busy: 8 clients active, retry` instead of an active client being reset mid-command (WinError 10054 / "did not answer rebootCaps").
- swkit: a busy refusal is retried with backoff for `SWKIT_BUSY_WAIT` s (default 20), then exits 3.
- swkit: `info --expect-kit VER` (per-arm version check: one `kit= expect=` line, exit 5 on a mismatch).
- README: audio capture gate steps.
- swkit `audio` / `clip --audio`: level summary (`peak_dbfs`, `nonzero_pct`, `first_sound_s`, `zero_s`). An all-zero capture is `ok: false` "digital silence": grc:d returned silence with rc 0 / drops 0 while the title played sound (OLED 2026-12-16, cause open).

## 0.8.4 (2026-12-16, streams work on the OLED; some captures were all-zero PCM)
- Fix: only the first audio stream per boot worked. After detaching a stream the main loop closed fd 1 (stdout); the next `accept()` returned fd 1, and that stream's detach then closed its own socket ("connection closed by console" on `clip --audio` / a second `audio`). stdout is now parked on the listener instead. swkit `audio` needs kit 0.8.4.

## 0.8.3 (2026-12-16, OLED: grcprobe video 151 / audio 236 pkts, audio 10 s VALID at peak -18 dBFS; 2nd stream per boot fails, see 0.8.4)
- Fix: the video-capture check read NACP byte 0x3034 (`screenshot`); `video_capture` is 0x3035. It now uses the libnx `NacpStruct` field, with a build-time `_Static_assert` on the layout. 0.8.0-0.8.2 refused retail titles (screenshot 0 = allowed) and accepted titles with capture off. swkit `audio` / `grcprobe` now need kit 0.8.3.

## 0.8.2 (2026-12-16, device: both grc:d streams 0 packets on a title with video_capture=0)
- `grcProbe video|audio <s>` / `swkit grcprobe video|audio [s]`: counts grc:d packets on one stream (no data kept) to diagnose capture: video 0 packets = no recording session for the running title.
- grcdBegin guard: an in-memory once-per-process flag first, the boot marker file only across kit reloads.
- Known: 0.8.1 audio blocks on the OLED (HOS 22.5) with the BeamNG diag forwarder (NACP VideoCapture 2) while game audio plays; cause still open.

## 0.8.1 (2026-12-16, device: audio still blocks, see 0.8.2)
- Fix: `audioStream` calls `grcdBegin` before the first Transfer (once per boot, same `grcd_begun` guard). 0.8.0 waited for Transfer to fail first, but on the OLED (HOS 22.5) Transfer blocks instead: with live game audio at −20 dBFS it returned nothing (`rc=0x0 stuck=1`) and Begin never ran. New `begin=skip` (`swkit audio --no-begin`): never call Begin; refuse unless one is recorded for this boot. swkit `audio` / `clip --audio` now require sysmodule 0.8.1.
- Reboot guard for shared consoles: `reboot`, `install-sysmodule --reboot` and `run --reboot-after` refuse while another tool's lease file names a different holder. Lease files: `--lease-file PATH` (repeatable), `$SWKIT_LEASE_FILE` (os.pathsep list), consoles.json `lease_file`; `{console}` = console name. Format: JSON with `owner` and `expires` (ISO 8601; naive = local time; .NET 7-digit fractions accepted). Absent or expired = free; unreadable = held. `--force-lease "<reason>"` overrides and reports the reason (`forced_lease`). `install-sysmodule --reboot` checks before uploading. The kit's own lease (`<state>/locks/<console>.lock`) works as before.
## 0.8.0 (2026-12-16, not yet device-tested)
- New sysmodule command `audioStream <s 1-600> [core=0-3] [prio=44-63] [force]`: streams what the console plays (the running title's final mix, from grc:d's game-recording feed) as PCM s16 stereo 48 kHz. Reply `AUDIO rate=48000 ch=2 bits=16 seconds= core= begun=new|boot`, then chunks (u32 LE length + PCM), a zero length, and `AUDIO END bytes= pkts= frames= drops= ts0= ts1= rc= stuck=`; then the connection closes. A sender thread streams it, so the main loop keeps serving other clients (a parallel `clip`).
- Capture only runs while the command runs. Reader thread on `core=` (default 2, off core 3), priority `prio=` (default 63, the lowest); 128 KB ring, drops counted. The sysmodule NPDM now allows cores 0-3 (was 3 only); the main thread stays on core 3.
- grc:d `Begin` may only be called once per boot (a second call aborts grc). The sysmodule calls it lazily, only when the first Transfer fails, and records it in `sdmc:/config/nx-autodev/grcd_begun` (boot epoch = network clock − uptime), written before the call, so a kit reload (`install-sysmodule` without reboot) refuses instead of calling it again. `begun=new` = this call started it, `boot` = already running.
- Refuses with no title running, or when the title's NACP has VideoCapture off (grc:d's Transfer hangs then); `force` skips the NACP check when the NACP can't be read. A reader that stays stuck in Transfer is reported (`stuck=1`) and blocks new audio until it returns.
- `swkit audio out.wav --seconds N [--core C] [--prio P] [--force]` writes a WAV. `swkit clip out.mp4 --audio [--audio-core C]` records audio on a second connection and muxes it as AAC; `av_offset_s` = audio start − first frame, from PC receive times (accuracy on hardware not measured). MCP: `switch_audio`, `switch_clip` `audio`.
- Forwarders / homebrew titles need NACP VideoCapture (offset 0x3034) != 0, otherwise `audio` refuses.
## 0.7.0 (2026-12-11)
- New sysmodule command `focus` -> `FOCUS state=app|home|applet|asleep|none|unknown app=<id> front=<id>`: what is in front of the user, from the pdm focus events, not pixels. Measured on an Erista (HOS 22.5): the running title gets InFocus when it is in front and OutOfFocus within ~1 s when HOME, the close prompt or sleep covers it; sleep adds a PowerStateChange. The hold-POWER menu (an overlay) changes neither pdm nor the screen capture, so neither source can see it.
- `focus` also reports `state=applet front=<id>` while a library-applet process (0100000000001xxx, other than qlaunch 1000 and overlayDisp 100c) is up with a title running: applets the title launches itself (controller 0x1003, swkbd, error applet with the title alive) may not move pdm focus. Counts as a dialog. Not yet measured on hardware.
- `focus` reports `none`, not `asleep`, for a sleep event while no title runs: right after a reboot the newest pdm event can be a sleep event logged before the reboot (seen on the OLED).
- `swkit focus` (CLI): prints the console state; refuses on sysmodules older than 0.7.0.
- `wait --screen` stays image-only: hbmenu runs under the forwarder title id (focus=app), so state would have hidden its NetLoader dialog (OLED runner LAUNCH-FAIL with the first 0.7.0 build).
- `screen` and `wait --screen dialog|other`: with a title running and `focus` available, console state decides. `state=app` turns an image `dialog` into `other` (in-game HUD false holds); home/applet/asleep in front of a title turns an image `other` into `dialog`. New fields `focus`, `dialog_source` (`state` or `image`) and `image_screen` (when state overrode the image). Older sysmodules, or no answer: the image classifier decides (`dialog_source=image`).

## 0.6.10 (2026-12-11, swkit only; sysmodule unchanged at 0.6.9)
- Fix: `screen` classified an in-game HUD as `dialog` (Gridmap v2: uniform floor under a blue sky matched the "uniform centre panel over a dimmed screen" rule), so callers refused to act and held the console. The rule now also needs the panel's edges: the dimmed sides at y=240 must differ from the panel. Regression fixture `tests/data/screens/game_hud_gridmap.rgb` (`other`); the Sleep dialog fixtures (both themes) and the error applet still classify as before.

## 0.6.9 (2026-12-05)
- The HOME-button LED is driven by the sysmodule itself; the PC doesn't need to do anything. Priority: `fileGet` / `filePut` → fast blink (75 ms on / off); any client command in the last 3 s → slow fade in / out (1.5 s each); an application running → `game` blip (200 ms on, 2 s off); otherwise off within ~5 s. A pattern is sent only when the state changes: no hidsys calls while idle. A controller attached while the LED is lit gets the pattern at the next change.
- `led <state>` pins a state; `led auto` (new, the default; `swkit led` with no state) returns to automatic. New states: `game`, and `attention` (on 1.8 s / off 0.2 s) for agents to pin when the operator must act on the console (clocks, settings), then `led auto`. `triple` is now 3 × 250 ms blinks + ~1.1 s pause.
- Fix: patterns set `totalMiniCycles` one short (slow faded in and cut out; triple had no pause).
- Tuned by eye on the Erista (all six states checked by the operator).
- Rename: the sysmodule builds as `nx-autodev.nsp` (NPDM name `nx-autodev`, reboot log `[reboot] nx-autodev`), patch `src/nx-autodev.patch`, mock `tools/mock_autodev.py`. Title id unchanged (`430000000000000B`); installing over an older build needs nothing else. Old private builds next to `exefs.nsp` (`exefs.nsp.reboot*`, `.unlock*`) and `config/switch-autodev-kit/` can be deleted.
- `swkit led` without a state = `led auto`.

Sysmodule `exefs.nsp` SHA-256 `0D68BA2658C10BAAC4D637A7E534C047A9F1063F298D08FFA809DED1A4B8FFFB`. 86/86 offline tests. Release smoke on the Erista (HOS 22.5.0): 46 checks covering install + reboot, doctor, screen / settle / shot / grid / diff / pixel, perf, resources, settings, crashes, all LED states, press, macro play, 10/10 `info` while a second client clipped, put / get 32 MB (SHA-256 equal), sync, rm, `launch --title`, close, `run --stdio none`, and the 0.6.7 `do` step files (home_reset, clip_now, deploy_and_run, `--dry` refusal) with `--brief`, which had only run on the mock before. OLED (Mariko, HOS 22.5.0): install over 0.6.6 + reboot back on HOME in 37 s, doctor 0 fail, LED, perf.

## 0.6.8 (2026-12-05)
Sysmodule `exefs.nsp` SHA-256 `A9E544A5A38A853851C36A568887EB5C3CC905FBA21630863DD2F7F740FC6D66`. 85/85 offline tests. Smoke-tested on the Erista: install + reboot (back on HOME in 33 s), `doctor` 0 fail, `perf` voltage from psm, `led` accepted on one attached controller (LED not checked by eye), `screen --settle`, 10/10 `info` calls while a second client clipped. The busy path itself is tested on the mock only.
- `perfStat` no longer reads the MAX17050 fuel gauge over raw i2c by default (split transactions share the bus with ptm / psm; a ptm fatal 2011-0102 was seen during 1 Hz polling). Battery voltage now comes from psm (`psmGetBatteryChargeInfoFields`); current (`batt_ma`, `batt_avg_ma`) is 0 with `fuel_gauge=0` unless `sdmc:/config/nx-autodev/allow_fuelgauge` exists.
- New sysmodule command `led off|on|slow|fast|triple` and `swkit led <state>`: the HOME-button LED as a status light (suggested: fast = transfer, slow = test running, triple = needs attention, off = idle). Needs a controller with a HOME LED; no input is sent, no lease needed. Requires sysmodule 0.6.8.
- swkit: a console that times out, drops the connection or answers `ERR busy` to `rebootCaps` is reported as busy (exit 3) and no longer as "not the nx-autodev sysmodule (stock sys-botbase ...)"; the wrong answer was cached for the whole process. Seen when a second client was clipping.
- `swkit launch --title <16-hex id>`: new sysmodule command `appTiles` lists installed titles in ns record order (the HOME tile order); swkit finds the title's tile (0-5 only), moves the selection with DLEFT / DRIGHT checking every frame, launches it, and fails if a different title started.
- `swkit screen --settle S`: re-reads until two frames agree on class, tile and image (dhash ≤ 6), for up to S s; result has `settled` and `reads`. Use it before acting on `dialog`: a launch-splash frame fading over hbmenu was read as a dialog.

## 0.6.7 (2026-12-03)
Tested against the mock sysmodule only (82/82 offline tests); not yet run on a console. swkit only; the sysmodule stays at 0.6.6 (`exefs.nsp` SHA-256 `955A58A141DD941FED0D0AF5CF558019881B0F874C378DC5516153ADC1B7B6C4`). Fewer tokens for agents that repeat the same console work:
- `swkit do STEPS.txt`: a step file of swkit commands plus `set` / `sleep` / `retry` / `try` / `expect` / `save` / `keep` / `on-fail` and `${vars}` (`--var`, built-in `${out}` / `${console}` / `${ts}`). Every step is checked before anything runs (exit 2, nothing touched; `--dry` checks only). The lease is taken once, and only when a step sends input, so read-only files (e.g. `clip`) run beside another owner's lease. One result: `ok`, `done`, `kept`, `files`, `failed` (line, step, error, code, on-fail results); exit code = the failed step's code. `--trace` adds one line per step.
- `--brief` / `SWITCH_BRIEF=1` on every command: long strings cut, long lists shortened to their last 3 values, lists of objects counted, objects 2 levels deep.
- MCP `switch_do` (runs with `--brief`); step files containing `--force` / `--ignore-lease` / `--token` are refused unless `SWKIT_MCP_ALLOW_FORCE=1`. MCP server reports its version as 0.6.7 (said 0.6.3).
- AGENTS.md §8 "Step files and saving tokens"; example step files in `recipes/` (boot_check, clip_now, deploy_and_run, home_reset), all checked by the tests.

## 0.6.6 (2026-12-02)
Sysmodule `exefs.nsp` SHA-256 `955A58A141DD941FED0D0AF5CF558019881B0F874C378DC5516153ADC1B7B6C4`. Checked on the OLED and the Erista: thread wakes 0.45-0.5 /s with an application running and 1.3 /s at HOME; 50 pipelined commands 54.5 → 52.9 ms; auto-unlock after reboot 10.6 s (OLED).

Quiet while idle (the sysmodule runs on core 3 only, but shares the L2 cache and memory bus with the game's cores):
- The touch / key / clickSeq workers block on an event the command signals instead of polling every 1 ms (upstream code: ~1000 wakes/s for the whole uptime). A command now starts its worker at once instead of within 1 ms; `ERR busy` is unchanged. A `touchCancel` / `clickCancel` sent while idle no longer cancels the next action.
- The watchdog sleeps between commands (was a 5 s tick).
- The main loop wakes only for work that is due: the launch counter every 1 s without an application and every 5 s while one runs, idle reaping only while clients are connected, the boot unlock as before. Commands still wake it at once.
- `sysinfo wakes=<n>`: thread wakes since boot; `swkit sysinfo --wake-rate 10` measures wakes/s.

## 0.6.5 (2026-12-02)
swkit only; the sysmodule stays at 0.6.3 (`exefs.nsp` SHA-256 `042C4ACDC77B44D9BEF7BE1809865D4FCB3198FB5CE08C852D5D2ABE35B376A1`).

- Stdio listener registrations with a lease, for any launcher that boots with plain `nxlink -s` (CI, other test runners): `swkit mux register --log F [--ttl S]`, `mux refresh`, `mux unregister`, or two plain files (`<ip>.target` + `<ip>.lease` with the expiry in Unix seconds).
- The listener stops itself (`nxmux.py --auto-stop GRACE`, 60 s for one swkit starts): no open stream and no live registration for GRACE seconds. A `.target` without a lease counts for 15 min, so a crashed client can't keep it up for ever. The reason (which registrations expired) goes to stdout and `mux.log`. This replaces 0.6.4's marker file / end-of-run check.
- `swkit run` / `doctor` register with a lease (run: timeout + 120 s).
- Stay-up mode: `swkit mux start [--idle-exit S]` (0 = never); switches a running auto-stop listener over (`NXMUX STAY`).
- `NXMUX?` reports the listener's state folder; `register` / `run` / `doctor` refuse a listener on another state folder instead of starting a second one. `swkit mux` status shows each registration's remaining lease.

## 0.6.4 (2026-12-02)
swkit only; the sysmodule stays at 0.6.3 (`exefs.nsp` SHA-256 `042C4ACDC77B44D9BEF7BE1809865D4FCB3198FB5CE08C852D5D2ABE35B376A1`).

- The stdio mux that `run` / `doctor` start is stopped again when the last registered run ends (`NXMUX STOPIDLE`: the mux itself checks that no console stream is open and no run is registered). It used to stay up for an hour and keep TCP 28771 from other tools, such as another project's own nxlink listener. A mux started with `swkit mux start` keeps running as before.

## 0.6.3 (2026-12-02)
Sysmodule `exefs.nsp` SHA-256 `042C4ACDC77B44D9BEF7BE1809865D4FCB3198FB5CE08C852D5D2ABE35B376A1`. Fixes from a security / robustness review; all checked on the OLED and the Erista.

Sysmodule:
- Command lines are split in place into at most 256 words (`ERR too many arguments`). Before, three unchecked heap copies were made before the auth check, so one long line could crash the sysmodule without a token.
- The rest of a split command line must arrive within 5 s in total (one byte every few seconds used to hold the service for hours); a `filePut` payload must keep at least 64 KB per 10 s, and a write error (SD full) closes the connection at once instead of draining the payload.
- Touch / key / `clickSeq` answer `ERR busy` while the previous action runs (the main loop used to wait on its lock, e.g. for a long `touchHold`); `touch` / `touchDraw` at most 64 points, `touchHold` at most 60 s; allocation failures answered; `configure mainLoopSleepTime` / `buttonClickSleepTime` clamped to 1 s / 5 s; keyboard key bit shift fixed (undefined for keys > 63; `keyMod` pairs stayed misaligned after a skipped key).
- A new client's poll slot no longer inherits the previous client's events (could drop a fresh connection at once).
- With a token: unauthenticated clients are closed after 10 s, are evicted first at the client cap, and never push out an authenticated client active in the last 30 s; their lines don't count as activity.
- Paths: components ending in `.` or a space are refused, a top-level name with `~` (FAT 8.3 alias) is protected; protected `filePut` swaps are journaled and repaired at boot.
- `netTest`: non-blocking connect with a 3 s limit, reply length bounded (a long word could send stack memory).
- `filePut` replies with the SHA-256 of what it received, hashed while the SD write runs (upload speed unchanged: 64 MB at 14.3 / 15.2 MB/s).
- clickSeq's `done` is sent under the main loop's lock (could land inside another reply); the watchdog checks that the stuck command is still the same one before shutting its socket; `rebootTo hw=` is only a fallback when detection fails.

swkit:
- `put` / `sync` verify the console's SHA-256; uploads send exactly the announced size (a file growing during upload sent extra bytes that the console read as commands); `sync` hashes local files while the console hashes and stores the verified hash in its manifest.
- Names from `fileList` with separators, `..` or control characters are refused (they become PC paths in `get` / `crashes --fetch`).
- The protocol is UTF-8 both ways (non-ASCII file names); nxlink is always stopped when `run` ends or fails; ffmpeg concat paths with `'` are quoted.
- MCP server: every call has a timeout, children get no stdin, `switch_cli` refuses `--force` / `--ignore-lease` / `--token` unless `SWKIT_MCP_ALLOW_FORCE=1`.
- nxmux: output from consoles nobody registered is capped (1 MiB per stream, file rotated at 4 MiB).
- swkit requires the sysmodule at 0.6.3.

## 0.6.2 (2026-12-02)
swkit only; the sysmodule stays at 0.6.1 (`exefs.nsp` SHA-256 `5FC88211CD81D916FD05B2957BAD3CC9AA9DB3843C12C0D0C48C0643C621589F`).

- `run --clip-on-crash` (opt-in): keeps the last `--clip-seconds` (10) of screen at `--clip-fps` (5) in PC memory and writes `crash_clip.mp4` + frames to the run folder when the app crashes; `--clip-always` saves `clip.mp4` after every run. Cost for the app: +0.6 % mean frame time at 5 fps (OLED, nxbench, 3 runs per arm). Verified with a real Data Abort on the OLED.
- `swkit diff REF.png`: live screen vs a reference grid PNG; `changed_pct`, `mean_diff`, `dhash_distance`, `--mask`, `--heatmap`, `--fail`. Includes a small PNG decoder (all five filter types).
- `clip --perf S`: telemetry during a recording: `<out>.perf.csv`, an `.srt`, and a soft subtitle track (mov_text) in the MP4.
- MCP: `switch_diff`; `switch_run` takes `clip_on_crash`, `switch_clip` takes `perf`.

## 0.6.1 (2026-12-02)
Sysmodule `exefs.nsp` SHA-256 `5FC88211CD81D916FD05B2957BAD3CC9AA9DB3843C12C0D0C48C0643C621589F`.

- Faster launch: `launchTile` checks for the profile picker every ~100 ms (was 500 ms) and presses A at once (was +300 ms), re-checking 150 ms later; R is released 300 ms after the process exists (floor 1 s, was 2 s). OLED: process start 3.17 → 2.49 s, hbmenu on screen 5.0 → 4.3 s (3 runs each). `swkit run` polls for hbmenu every 0.1 s. An A press can never reach hbmenu: the picker loop ends when the process exists, before hbmenu is drawn.
- Faster boot unlock: after a remote reboot HOS shows the lock screen for ~1 s and then turns the display off by itself (measured with no input at all on the OLED, Screen Lock on); it takes 1-2 HOME presses to come back. The unlock now presses HOME every 2.5 s while the screen is dark (was 8 s) and checks every 1 s (was 2 s). OLED: HOME reached 20.7 → 12.2 s after the system menu starts; Erista (no Screen Lock): 18.5 → 2.4 s.
- `resStat` / `swkit resources`: kernel resource use of the System group (shared by am, qlaunch and every sysmodule: sessions, events, threads, transfer memories, memory) and of the applet pool. `doctor` warns when free headroom runs low (memory is left out: the System pool is always ~99 % committed). OLED, 6 launch / close cycles: sessions +17 after the first 3, flat after that; no per-launch growth visible at this level (a leak inside am's own handle table would not show here).
- swkit requires the sysmodule at 0.6.1.

## 0.6.0 (2026-12-02)
Sysmodule `exefs.nsp` SHA-256 `34313199CA62DF3E2C59A0C81FFFAD55630A07893BA8933497FA8D79403E0E52`.

Sysmodule:
- Watchdog thread: when a command makes no progress for 45 s, its client socket is shut down, so a blocked socket call returns and the service keeps serving (`sysinfo watchdog=<n>` counts these).
- `fileGet off=<byte> max=<bytes>`: read part of a file; the reply carries the total size.
- `setSleep <handheld> <console>`: Auto-Sleep plans through set:sys (0-5, 5 = Never; 6-7 accepted as raw values: an OLED on HOS 22.5 reported docked plan 6).
- Screen Lock unlock: ZR ×3 with 100 ms gaps (was 300 ms); OLED Screen Lock → HOME ~2 s.

swkit:
- `get` downloads a whole folder (recursive) when REMOTE is a folder; empty folders work.
- `tail REMOTE [-n N] [-f]`: the end of an SD log file; `-f` follows it as it grows (handles rewrites).
- `clip out.mp4`: screen recording with two capture requests in flight. OLED: ~30 fps on HOME; app frame time +2.2 % at full rate, +0.9 % at 10 fps (nxbench, 3 cores). Encodes with ffmpeg (`$FFMPEG` / PATH) at constant 30 fps from the real frame times; `--frames-only` without ffmpeg.
- `settings`: shows Auto-Sleep / Screen Lock / theme; `--auto-sleep` / `--docked-sleep` change Auto-Sleep and return the old value.
- `sync --delete` refuses top-level folders and refuses to delete more than half of a folder (> 20 files) unless `--force`; checked before anything is uploaded.
- `tools/swkit_mcp.py`: MCP server (stdio, no dependencies) exposing swkit as agent tools; `switch_shot` returns an image.
- Requires the sysmodule at 0.6.0.

Investigated, not added: starting an application directly from the sysmodule. `ns:dev LaunchApplicationForDevelop` exists only up to 9.2.0, and `pgl` launches do not register the process with `am` as an application; only qlaunch can create applications. Launching stays on-console `launchTile` (title override).

Verified on hardware (OLED): install + reboot through Screen Lock with 100 ms gaps; `tail` of a 170 KB log; folder `get`; `clip` 33.5 fps on HOME; nxbench A/B with a clip running; `settings` change and restore; 62 offline tests.

## 0.5.2 (2026-12-02)
Sysmodule `exefs.nsp` SHA-256 `374D5F50AB69B4742E0622DBA6631FCD751F37206A8A83A8F58EC91F5F2035D3`.
- `fileDel` / `swkit rm` also delete an empty folder (reply `OK dir`; `rm` reports `"dir": true`). Non-empty folders are refused, never deleted recursively; protected paths still need `force`.
- swkit requires the sysmodule at 0.5.2.

## 0.5.1 (2026-12-02)
Cleanup after a full code review; stock sys-botbase support dropped; large transfers fixed. Sysmodule `exefs.nsp` SHA-256 `57368D3DFBD74DC551945DF065E88F960714F0EA6C520BFD66BFD078BAA106DA`.

Large files:
- `get` (Switch → PC) could hang the sysmodule on any file above 500 KB: `fileGet` sent each 500 KB block with one blocking `send()`, larger than the socket's TX buffer (256 KB max), and that call could block forever inside the console's socket service (SO_SNDTIMEO did not fire). The main loop stopped and every later client was reset until a manual reboot; 0.5.0 does it too (Erista: stalled after 5 blocks, OLED after 1). Bulk sends (`fileGet`, `pixelPeekBin`) now go out in 32 KB non-blocking pieces after `poll(POLLOUT)`, and give up after 15 s without progress.
- On the PC side the receive buffer grew by `bytes +=` (quadratic copying) and the whole download had a flat 120 s timeout. Downloads now stream to `LOCAL.part` with SHA-256 (renamed when complete); the timeout is per chunk (30 s without data), not per file.
- `filePut` (PC → Switch) refused sizes of 4 GiB and above; the limit is now 1 TiB (FAT32 cards still stop at 4 GiB − 1, exFAT does not).

Sysmodule:
- Paths take `%XX` escapes (space = `%20`), so names with spaces work in every file command; control characters are refused.
- `filePut` with a bad or protected path is refused before the payload and the connection closed (it used to receive the whole payload first).
- Command latency: no main-loop sleep, several queued lines handled per wake. OLED: 2.4 ms per command (was ~10 ms), 10 pipelined commands 3.8 ms.
- `fileList` reads directories in bulk; `screenGrid` at native size is written in one call; mkdir cache in `filePut`.
- Key / click threads are created on first use. `pixelDiag`, the 0.3 folder migration and the old config fallbacks are removed. `rebootCaps` reports `kit=0.5.1`.

swkit:
- Requires the sysmodule at 0.5.1 or newer. Stock sys-botbase and other forks are refused with a clear error (`info` and `doctor` report them; `install-sysmodule` and `reboot` work from 0.3 on, to update). All fallbacks are gone, and `tools/jpegdc.py` with them.
- `sync`: a per-console manifest skips hashing of files unchanged since the last sync; `--verify` hashes everything; `--delete` removes remote files that are not local; one retry per file on a fresh connection.
- `--console a,b`: output files and folders are made per console (folders get `<name>/`, files `.<name>` before the extension), so parallel runs never write the same file.
- `run`: shorter waits (NetLoader check, crash check, hbmenu poll). `--no-stdio` removed (use `--stdio none`).
- Socket reads use a growing `bytearray`; `put` reports the console's refusal reason when the console closes mid-upload.
- Mock and tests updated: no stock mode; new tests for streamed large downloads, spaces in paths, early `filePut` refusal, sync manifest / `--verify` / `--delete`, per-console fan-out paths and the old-build refusal.

Verified on hardware (OLED, Horizon OC, Screen Lock on; Erista):
- OLED: 1.3 GB upload 14.3 MB/s and download 23.4 MB/s, SHA-256 identical; a download killed after 5 MB leaves the sysmodule answering; spaces and `%` in paths through `sync` / `ls` / `get` / `rm`; sync manifest and `--delete`; `doctor`; `install-sysmodule --reboot` back to HOME through Screen Lock in 38 s.
- Erista: install + reboot back to HOME in 33 s; the 11.8 MB download that hung 0.5.0 completes in 1.2 s; command 2.6 ms.

## 0.5.0 (2026-12-01)
Development aids. Sysmodule `exefs.nsp` SHA-256 `9136D79713D5BCA500AB72D220DEB8D3701723DC0CCB78538DBE052ACCDACAB0` (Mariko OLED and Erista).

Sysmodule:
- `perfStat`: clocks, temperatures, battery current / voltage, performance mode, title. `sysCheck`: auto-sleep, Screen Lock, theme, SD space. `netTest`: the console opens a TCP connection to the PC. `inputState`: physical controller state, plus every button in hid's sample history since the previous call.
- Launch counter: application process changes since boot (polled once per second), in `sysinfo`, `perfStat`, `sysCheck`.
- `rebootCaps` reports `kit=0.5.0`.

swkit:
- `doctor`: one pass/fail report covering reachability, sysmodule version, console settings, SD space, launches since boot, the reboot plan, lease, nxlink, and whether the console reaches the PC's stdio port.
- `run` crash capture: a new Atmosphère crash report is fetched and symbolized with addr2line, the error dialog is closed, and the run exits with code 1 and `crash.backtrace`. `symbolize` does the same for any report.
- `perf` and `run --perf-every`: telemetry CSV with a min/avg/max summary. Measured overhead is within noise (README "Telemetry").
- `wake [--unlock]`: wakes the screen with HOME; closes the crash dialog with A.
- `run --reboot-after N`: reboots first when the console has N or more launches since boot.
- `macro play|record`: macro files with press / hold / stick / touch / wait / screen check / screenshot steps.
- `--console a,b`: runs one command on several consoles in parallel and prints one combined JSON.
- New screen class `error` (the crash dialog) in `classify`; it was reported as `dark` before.
- `consoles.json` and macro files may start with a UTF-8 BOM (Windows editors).
- Builds older than 0.5.0 are never sent the new commands (they don't answer unknown commands). `doctor` reports them as `warn`; `perf` and `macro record` refuse.
- `tools/nxbench`: a load NRO for overhead A/B tests; its `crash` argument crashes on purpose.

Verified on hardware:
- OLED: `doctor`; crash run (PC → `crash_now main.c:35`, dialog closed, back on HOME); telemetry A/B (7 runs); `wake` on the crash dialog; macro play; macro record of a virtual tap and hold; `run --reboot-after 1` (rebooted to Horizon OC, Screen Lock passed, then ran).
- OLED + Erista: install of the new build on both; `--console oled,erista run nxbench --perf-every 1`, with stdio from both arriving in parallel through the mux.
- 68 offline tests pass.

## 0.4.6 (2026-12-01)
Sysmodule `exefs.nsp` SHA-256 `474DE60E38C1FFEC6A1C58E446B37F86572A0AC46876917E554C81BA49297ADB` (Mariko OLED and Erista):
- Screen Lock ("Press the same button three times") is handled. New screen class `lock3` (sysmodule `screenClass` and swkit `classify`; the old PC rule never matched the real screen). The auto-unlock presses ZR ×3, 300 ms apart, on it. Before, it stopped ("past the Start screen") and the console went back to sleep ~10 s later. Measured on the OLED with Screen Lock on: HOME 20.6 s after boot without PC presses (Basic White) and 20.7 s (Basic Black). `swkit reboot` does the same (ZR ×3, up to 3 tries).
- Boot options re-tested on the OLED with 0.4.6:
  - entry 1 (RTC reason written and read back): back after 39 s;
  - entry 2 = autoboot (plain reboot): back after 37 s;
  - guard refusals: kip missing, entry not found, list 1 not present, kipmatch on entry 0.
- swkit 0.4.6; `tests/data/screens/light_lock3.rgb` fixture.

## 0.4.5 (2026-12-01)
Sysmodule `exefs.nsp` SHA-256 `0B52FC9D32C40B8A577F313681C1A7296672E5E859D7841F273D6CDAC7A6E59D` (Mariko OLED and Erista):
- Mariko: `rebootTo N` where N is hekate's autoboot entry reboots plainly (no RTC reboot-reason write), same as entry 0. Verified on the OLED (entry 2 = autoboot): back after 38 s, sysmodule unlock to HOME 20 s later without PC presses.
- `rebootCaps` reports `kit=0.4.5`. swkit 0.4.5 (version aligned with the sysmodule; no CLI changes).

## 0.4.4 (2026-12-02, PC only)
- Build detection: nx-autodev is recognised by `kit=` in the `rebootCaps` reply. Other forks that also answer `rebootCaps` (but have no `screenGrid` / file commands) are now treated like stock instead of timing out.
- `run --stdio none` / `--no-stdio` uploads with `nxlink -s` too and stops nxlink once the upload is done; without `-s` nxlink can exit before the NRO is fully sent.
- Verified on a Mariko (OLED, HOS 22.5, sysMMC, hekate autoboot) with 0.4.2: install over a previous fork, `setup` (entry 0 = plain reboot), parallel uploads to two consoles (numbers in README). 54 offline tests.

## 0.4.3 (2026-12-02, PC only; sysmodule unchanged from 0.4.2)
- `tools/nxmux.py`: one PC-wide nxlink stdio listener on TCP 28771 that routes each console's app output by source IP to the log its run registered. `swkit run` starts it on demand (`--stdio mux`, default), so several sessions / consoles can run apps in parallel and each gets only its own console's output; `--stdio direct` keeps nxlink's own server. Upload still uses `nxlink -s`, whose own server failing to bind is expected (`nxlink.log`).
- `swkit mux [status|start|stop]`. Run results gain `stdio`, `stdio_connected`, `nxlink_log`, `mux_note`, `hint`.
- 52 offline tests (two-console routing over 127.0.0.1 / 127.0.0.2, `run` through the mux with a stand-in nxlink).

## 0.4.2 (2026-12-01)
Reboot planner. Sysmodule `exefs.nsp` SHA-256 `E88EE1797F49B63AACBCDD2F40B8E3267D827DCD740E1C27E5307A2AA54331B6` (Erista, sysMMC):
- Default is "boot the way it booted": entry 0 = plain reboot on both models (Mariko too when hekate has autoboot; refused without autoboot).
- Kip guard is opt-in (`kipmatch=`); the old `hoc` default is gone, so clean consoles without overclocking work out of the box.
- NAND guard: the target entry must boot the running NAND (Atmosphère spl config 65007 vs `emummcforce` / `emummc_force_disable` / `emummc.ini`); `nandany` overrides. `stock=1` entries are refused.
- Erista reboot-chain check: `reboot_payload.bin` present, `power_menu_reboot_function=payload`, hekate autoboot set; `chainok` for modchip boots.
- New `bootInfo` command (hardware, NAND mode, autoboot, reboot payload, every entry with NAND / kips / stock).
PC:
- `swkit setup [--entry N --list L] [--kipmatch S] [--chain-ok] [--save NAME]`: reads `bootInfo`, recommends an entry (or returns a `question` for the user), dry-runs it, saves to consoles.json.
- `swkit reboot --nand-any --chain-ok`; exit 10 for every guard refusal.
- README split: short human intro on top, technical reference below. 50 offline tests.

## 0.4.1 (2026-12-01)
Sysmodule `exefs.nsp` SHA-256 `51E0BF4587CC542D39B69BCFA7921B2033E5B5084ADC7A5B2D57D9B141FAD9B4` (Erista, Basic White and Basic Black):
- New `launchTile <0-5> [R|none]`: verifies HOME + tile from a fresh frame (no input otherwise, also none while an application runs), holds R (title override), presses A, presses A on the profile picker, releases R once the application process exists (at least 2 s). Reply `OK pid=.. title=.. ms=.. override=1 picker=1`. Measured: hbmenu 3.1–3.2 s after the command, picker included, in both themes.
- Screen class `picker` on the console (and `screenClass`), measured in both themes. Why not a real launch API: libnx marks every `ns:dev` launch call as removed (LaunchApplicationForDevelop after 9.2.0, the StorageId / FromHost variants after 17.0.1); `pmshellLaunchProgram` starts a process the HOME menu does not manage.
PC:
- `swkit launch [--tile N] [--no-override]`; `swkit run` uses `launchTile` on 0.4.1+ consoles (R+A from the PC on older builds).
- `classify` detects the profile picker in both themes (the old rule was light-only and unverified). 44 offline tests.

## 0.4.0 (2026-12-01)
Renamed **switch-autodev-kit → nx-autodev** (repository, docs, folders). Sysmodule `exefs.nsp` SHA-256 `6352B36A912D111A18AA7E760B55F55026B8C4534A03E2424C6536E62F94DED8`; plus:
- The unlock presses **ZR** instead of A on the Start screen (sysmodule and `swkit reboot`; also ZR×3 on the HOME-lock screen). Any button unlocks; ZR is ignored on HOME and by the Sleep dialog (both checked on the Erista), so a misclassified frame can no longer launch the selected tile or confirm a dialog.
- SD folder `sdmc:/config/switch-autodev-kit/` → `sdmc:/config/nx-autodev/` (token, allow_memory, unlock flag + log). At boot the sysmodule moves `token` and `allow_memory` from the old folder if the new one has none, and accepts an `unlock_once` flag in either folder, so the remote update from 0.3.x (whose `rebootTo` writes the old path) still unlocks. Both folders are write- and read-protected.
- PC state folder `%LOCALAPPDATA%\switch-autodev-kit` → `%LOCALAPPDATA%\nx-autodev` (`~/.local/state/nx-autodev`); leases / ALERT files in the old folder are no longer seen. `~/.config/switch-autodev-kit/consoles.json` is still read as a fallback.
- `rebootCaps` reports `kit=0.4.0`.

## 0.3.3 (2026-12-01)
Remaining items from the independent review. Sysmodule (`exefs.nsp` SHA-256 `984C4F69CA802EF2482C888D245A53132DE03130CE1B37D72EA328AA9D554B8D`, tested on Erista with Basic White and Basic Black):
- Auto-unlock rewritten: screen classified from its layout on the 160×90 grid (start / HOME / dialog / black, theme-independent) instead of JPEG size, run as a state machine in the poll loop (commands keep working during the unlock). Black → HOME click (asleep after boot), start → A, HOME → done; 12–16 s after qlaunch in both themes, no PC presses. 0.3.2's size classifier confirmed the light Sleep dialog in a test; dialogs are now never pressed. New `screenClass` command.
- Optional access token (`config/switch-autodev-kit/token`, `auth <token>`, constant-time compare; wrong token closes the connection).
- Memory commands (`peek*`, `poke*`, `pointer*`, `freeze*`) disabled unless `config/switch-autodev-kit/allow_memory` exists; the freeze thread is only created then.
- Write protection extended to boot files (`payload.bin`, `boot.dat`, `boot.ini`, `exosphere.ini`, `hbmenu.nro`) and `config/switch-autodev-kit/`; `fileList` / `fileGet` of `Nintendo/`, `emummc/`, `backup/`, `config/switch-autodev-kit/` need `force` (`fileHash` answers `-`).
- Clients: `TCP_NODELAY`, cap of 3 (the least recently active client is dropped, abortive close), 10 min idle drop, failed `accept` drops the oldest client instead of resetting the listener, held buttons / sticks released when their client disconnects, `clickSeq`'s `done` only to its client.
- `fileGet` sends directly and closes the connection on a read error or short send (no zero-filled data).
- `rebootCaps` reports `kit=`, `auth=`, `memory=`.
- Measured limit: the socket pool holds ~6 sockets and keeps a dropped socket until the peer closes it.
PC:
- `swkit classify` uses the same theme-independent rules (dark HOME was classified `dark` before, so `reboot` / `run` failed in the dark theme) and detects the Sleep / power dialog in both themes. Fixtures from real grabs in `tests/data/screens/`.
- `--token` / `SWITCH_TOKEN` / consoles.json `"token"`; `ls` / `get --force`.
- Feature detection from `rebootCaps` once per console (no 1.5 s probe, no permanent downgrade after one `ERR`); title from `sysinfo` (no debugger attach).
- Exit codes: 9 unreachable, 11 back but not on HOME (was 7); `run` timeout exits 4 and a failed nxlink is an error; `wait` needs a condition.
- Leases: mkdir mutex; `run` / `reboot` / `install-sysmodule` restore the caller's own longer lease.
- Fixes found on the device: `reboot` did not authenticate its raw socket; the back-to-HOME check gave up on the first HOME frame while the tile highlight was still fading in (now 6 s).
- `consoles.json` git-ignored. 43 offline tests.

## 0.3.2 (2026-12-01)
Fixes from the independent review. Sysmodule (`exefs.nsp` SHA-256 `3AB07A37FE9D62179051AC8BBAD5DCBAFF14A2AEDE624DF386CD6947541BE260`, tested on Erista):
- Heap overflow: a line over 22 KB without a newline overran the line buffer and crashed the sysmodule; the client is now dropped.
- `filePut` framing: a malformed size (e.g. a path with a space), an unsupported option or an incomplete payload replied an error but kept the connection, so the file body was parsed as commands. Size parsed strictly; any framing error closes the connection after the reply. The `legacy` path is removed.
- `filePut` replace is no longer delete + rename: the old file is moved to `<path>.bak`, the new one renamed in, `.bak` deleted; rolled back on failure (protects `exefs.nsp`).
- Paths with empty or `.` components (`./atmosphere/...`, `a//b`) and overlong paths are refused.
- Clients that hang up without data (POLLHUP / POLLERR) are dropped; dropped sockets are shut down (stdout could keep a dup open).
- Device checks: overlong line, bad size, path with space, stalled upload, path bypasses, `.bak` swap; no crash, heap stable.
PC:
- `swkit` validates SD paths before sending (no spaces, `..`, `:`, `\`, leading `/`) and keeps the JSON contract for any unexpected exception.
- `install-sysmodule` refuses files that are not a PFS0 image. `put --legacy` removed. 36 offline tests.

## 0.3.1 (2026-12-01)
Sysmodule (`exefs.nsp` SHA-256 `E1A5F8B9AAFE55F7F1E7BC0426985780ED51E2FD4F84AF3F9C5ED0C031CB5905`, tested on Erista):
- Fix: `rebootTo` failed with "sdmc mount failed rc=0x559" after any file command (0.3.0 mounted sdmc twice), so `install-sysmodule --reboot` could not reboot. A returned `rebootTo` (dry run, guard) also left file commands broken.
- `filePut` rewritten: direct fs writes, receive and SD write overlap (writer thread on two halves of the capture buffer, static stack, no heap), file size reserved in 4 MB steps inside the writer. Uploads are now Wi-Fi bound: 20 MB 6.5 → 9.5 MB/s, 200 MB 6.75 → 8.4 MB/s (best runs). The reply reports device timing; `legacy` selects the old path for A/B.
- New `fileHash` (SHA-256 of one or more SD files).
PC:
- `swkit sync LOCAL_DIR SD_DIR`: one connection, compares sizes, then SHA-256 on the console, uploads only changed files (unchanged 202 files / 22 MB: 1.2 s). `--dry`, `--size-only`; falls back to size-only on older sysmodules.
- `swkit put` streams the file (no full read into memory), reports device timing, `--legacy`.
- Fix: a failed reboot crashed with a TypeError instead of JSON; a "no reboot" refusal now returns code 5 at once instead of waiting 120 s.
- 34 offline tests.

## 0.3.0 (2026-12-01)
Sysmodule (`exefs.nsp` SHA-256 `AFB253697115E0BE6AF03BC969204C031F2212019B5CDF9F58FF283617DB3291`, tested on Erista, HOS 22.5.0, Atmosphère 1.12.2):
- Latency: replies flushed immediately, main loop sleep 50 → 5 ms, chunked hex output. Round trip 100 → 10 ms, screenshot 151 → 64 ms.
- Screen recognition on the console: `screenGrid`, `pixelAt`, `screenHash`, `screenTiming` (DC-only JPEG decode, 160×90, 23 ms capture + 12 ms decode).
- `pixelPeekBin` (binary JPEG), `sysinfo`, `fileList` / `fileGet` / `filePut` / `fileDel` (atomic writes, protected system folders).
- Auto-unlock verified end to end (reboot to HOME with no script presses, ~35 s).
- Raw-stream screen access (step 1) removed: refused with rc 0x668ce on retail units.
PC:
- `tools/swkit.py` replaces `switch_control.py`, `sbreboot.py` and the PowerShell scripts: one cross-platform CLI with screen classification, `wait`, `run` (HOME → hbmenu → NetLoader → nxlink), `close`, files, crash reports, leases, ALERT files, verified reboot + back-to-HOME, `install-sysmodule`, `bench`. Stock sys-botbase supported with fallbacks.
- `tools/jpegdc.py`: bit-identical Python port of the decoder. `consoles.json` support. Mock rewritten (kit / `--stock`), 31 offline tests.

## 0.2.0 (2026-12-01)
- Unlock flag folder renamed to `sdmc:/config/switch-autodev-kit/` (patch + rebuilt binary). No other code change. The first reboot from a 0.1.x build into 0.2.0+ skips the auto-unlock once (old and new folder differ).
- `exefs.nsp` rebuilt from upstream 45b6a641 + `src/sys-botbase-v2.5-lowmem.patch` (devkitA64 GCC 16.1, libnx 4.12), SHA-256 `F6D2F64DFE6728706133278EF93E81DF8D8175E269FBC8DA519CB37ADAD6A232`. Not yet re-run on hardware.
- Whole repository licensed GPL-3.0 (stated in README).

## 0.1.0 (2026-12-01)
First public layout.
- Sysmodule `sd/atmosphere/contents/430000000000000B/exefs.nsp` (SHA-256 `9A451B6B8865130E50E140309D40BE1B1362BED40ABDE977003D9F2DAEC0FBF8`), based on sys-botbase v2.5 (45b6a641):
  2 MiB heap + `sb_efficiency=1`, reserved 0x7D000 capture buffer, pixelPeek JPEG fallback, argstr leak fix,
  per-client socket timeouts, new commands `pixelDiag` / `rebootCaps` / `rebootTo`, optional one-shot boot unlock.
  Tested on Erista and Mariko (OLED), Atmosphère, HOS 22.5.
- `src/`: patch (comments cleaned, code unchanged; LF line endings so it applies to upstream) + build instructions.
- `tools/`: `switch_control.py` and `sbreboot.py` (host via `--host` / `SWITCH_HOST`, no hardcoded addresses),
  `SwitchKit.ps1` (screen classifier, leases, alerts), `switch-reboot.ps1`, `switch-recover.ps1`, `mock_botbase.py`.
- Docs: README, AGENTS.md, docs/AUTOMATION_GUIDE.md. Offline tests in `tests/`.
