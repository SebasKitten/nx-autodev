# Building the sysmodule

Toolchain used for the shipped binary: devkitPro **devkitA64** (GCC 16.1) with **libnx 4.12**. Other recent versions should work; the result will not be byte-identical.

1. Install devkitPro (pacman) with the `switch-dev` group.
2. Upstream sys-botbase at commit `45b6a6419624ed1a1f34aabc9f37336d5f130e61`:
   ```
   git clone https://github.com/olliz0r/sys-botbase
   cd sys-botbase
   git checkout 45b6a6419624ed1a1f34aabc9f37336d5f130e61
   ```
   (The `Atmosphere-libs` submodule is not needed.)
3. Apply the patch (LF line endings; on Windows add `-c core.autocrlf=false` if your checkout converted files to CRLF):
   ```
   git apply /path/to/nx-autodev/src/sys-botbase-v2.5-lowmem.patch
   ```
4. Build: `export DEVKITPRO=/opt/devkitpro` and `make`. A `-Wformat-truncation` warning in `reboot_core.h` is expected (entry names are cut at 95 chars).
5. Install: `sys-botbase/sys-botbase.nsp` → `sdmc:/atmosphere/contents/430000000000000B/exefs.nsp` (+ `flags/boot2.flag`), or `swkit install-sysmodule sys-botbase/sys-botbase.nsp --reboot` when a kit build already runs.

The shipped `exefs.nsp` was built exactly this way from a fresh upstream archive. Rebuilds elsewhere may differ in hash; compare behaviour, not bytes.

## Testing the decoder on a PC

`dcgrid.h` is plain C99 and builds on a PC. Compare its output with an exact reference
(`ffmpeg -i frame.jpg -vf scale=160:90:flags=area -f rawvideo -pix_fmt rgb24 ref.rgb`): mean absolute difference is ~0
for 4:4:4, < 0.5 for 4:2:2 and 1-3 for 4:2:0 / 4:4:0 captures (coarser chroma).

## What the patch changes

| File | Change |
|---|---|
| `args.c` | free `argstr` on empty lines (leak) |
| `main.c` | 2 MiB heap, 0x8000 thread stacks, `sb_efficiency = 1`, reserved capture buffer (`pixelPeek` = shared capture + hex), per-socket timeouts, immediate reply flush, no loop sleep, MSG_PEEK line reader (up to 32 queued lines per wake), line-length cap, client table (cap 3, idle drop, abortive close of dropped clients, `TCP_NODELAY`), auth / memory gate before every command, auto-unlock steps in the poll loop, freeze thread only with `allow_memory`, key / click threads created on first use, watchdog thread, `rebootCaps` / `rebootTo` |
| `autodev_ext.h` | `pixelPeekBin`, `screenGrid`, `pixelAt`, `screenHash`, `screenTiming`, `sysinfo`, `fileList` / `fileGet` (32 KB poll-gated sends) / `filePut` (overlapped writer thread, up to 1 TiB) / `fileHash` / `fileDel`, `%XX` path escapes, protected-path lists, screen classifier + `screenClass`, auto-unlock state machine, token / `allow_memory` handling, release of held inputs on disconnect |
| `dcgrid.h` | DC-only baseline JPEG decoder (one RGB value per 8×8 block, no IDCT, no heap) |
| `reboot_core.h` | hekate ini parsing + kip guard, Erista plain / payload reboot, Mariko RTC reboot reason, unlock flag |
