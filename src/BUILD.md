# Building the sysmodule

The sysmodule source is in [`sysmodule/`](../sysmodule): olliz0r/sys-botbase at commit `45b6a6419624ed1a1f34aabc9f37336d5f130e61` (GPLv3), imported unchanged, with the nx-autodev changes as normal commits on top (`git log -- sysmodule`). The `Atmosphere-libs` submodule of upstream is not needed and not included.

Toolchain used for the shipped binary: devkitPro **devkitA64** (GCC 16.1) with **libnx 4.12**. Other recent versions should work; the result will not be byte-identical.

1. Install devkitPro (pacman) with the `switch-dev` group.
2. Build:
   ```
   export DEVKITPRO=/opt/devkitpro
   cd sysmodule
   make
   ```
   A `-Wformat-truncation` warning in `reboot_core.h` is expected (entry names are cut at 95 chars).
3. Install: `sysmodule/sys-botbase/nx-autodev.nsp` → `sdmc:/atmosphere/contents/430000000000000B/exefs.nsp` (+ `flags/boot2.flag`), or `swkit install-sysmodule sysmodule/sys-botbase/nx-autodev.nsp --reboot` when a kit build already runs.

Rebuilds elsewhere may differ in hash; compare behaviour, not bytes. To see exactly what nx-autodev changes against upstream: `git diff <import commit> -- sysmodule` (the commit titled "Import sys-botbase 45b6a64 …").

## Testing the decoder on a PC

`dcgrid.h` is plain C99 and builds on a PC. Compare its output with an exact reference
(`ffmpeg -i frame.jpg -vf scale=160:90:flags=area -f rawvideo -pix_fmt rgb24 ref.rgb`): mean absolute difference is ~0
for 4:4:4, < 0.5 for 4:2:2 and 1-3 for 4:2:0 / 4:4:0 captures (coarser chroma).

## What nx-autodev changes in sys-botbase

| File | Change |
|---|---|
| `args.c` | free `argstr` on empty lines (leak) |
| `main.c` | 2 MiB heap, 0x8000 thread stacks, `sb_efficiency = 1`, reserved capture buffer (`pixelPeek` = shared capture + hex), per-socket timeouts, immediate reply flush, no loop sleep, MSG_PEEK line reader (up to 32 queued lines per wake), line-length cap, client table (up to 8 clients, idle drop, abortive close of dropped clients, `TCP_NODELAY`), auth / memory gate before every command, auto-unlock steps in the poll loop, freeze thread only with `allow_memory`, key / click threads created on first use, watchdog thread, `rebootCaps` / `rebootTo` |
| `autodev_ext.h` | screen capture / grid / hash / classifier, `sysinfo`, file list / get / put / hash / delete, protected-path lists, auto-unlock state machine, token / `allow_memory` handling, release of held inputs on disconnect, perf sampling, game audio capture over grc:d (abandonable reads) |
| `dcgrid.h` | DC-only baseline JPEG decoder (one RGB value per 8×8 block, no IDCT, no heap) |
| `reboot_core.h` | hekate ini parsing + kip guard, Erista plain / payload reboot, Mariko RTC reboot reason, unlock flag |
| `Makefile`, `sys-botbase.json` | output named `nx-autodev`, title id / name |
