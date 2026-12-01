# Changelog

## 0.3.2 (2026-12-01)
Fixes from the independent review (docs/REVIEW-2026-12-01.md). Sysmodule (`exefs.nsp` SHA-256 `3AB07A37FE9D62179051AC8BBAD5DCBAFF14A2AEDE624DF386CD6947541BE260`, tested on Erista):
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
