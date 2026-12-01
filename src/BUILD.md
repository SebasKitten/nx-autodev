# Building the sysmodule

Toolchain used for the shipped binary: devkitPro **devkitA64** (GCC 16.1) with **libnx 4.12**. Other recent devkitA64/libnx versions should work; the result will not be byte-identical.

1. Install devkitPro (pacman) with the `switch-dev` group.
2. Get upstream sys-botbase at commit `45b6a6419624ed1a1f34aabc9f37336d5f130e61`:
   ```
   git clone https://github.com/olliz0r/sys-botbase
   cd sys-botbase
   git checkout 45b6a6419624ed1a1f34aabc9f37336d5f130e61
   ```
   (The `Atmosphere-libs` submodule is not needed.)
3. Apply the patch (LF line endings; on Windows use `-c core.autocrlf=false` if your checkout converted files to CRLF):
   ```
   git apply /path/to/switch-automation-kit/src/sys-botbase-v2.5-lowmem.patch
   ```
   It touches `sys-botbase/source/args.c`, `sys-botbase/source/main.c` and adds `sys-botbase/source/reboot_core.h`.
4. Build:
   ```
   export DEVKITPRO=/opt/devkitpro
   make            # in the repo root, or in sys-botbase/
   ```
   A `-Wformat-truncation` warning in `reboot_core.h` is expected and harmless (entry names are truncated to 95 chars).
5. Install: copy `sys-botbase/sys-botbase.nsp` to `sdmc:/atmosphere/contents/430000000000000B/exefs.nsp` and create `flags/boot2.flag` in that folder.

Checked 2026-12: the patch applies cleanly to a fresh upstream archive and builds with the toolchain above; the output has the same size as the shipped `exefs.nsp` but a different hash (build environment differences). The shipped binary is the one that was tested on hardware.

## What the patch changes (map)

| File | Change |
|---|---|
| `args.c` | free `argstr` on empty lines (leak) |
| `main.c` `HEAP_SIZE` / `THREAD_SIZE` | 2 MiB heap, 0x8000 thread stacks |
| `main.c` `__appInit` | `socketInitialize` with `sb_efficiency = 1` |
| `main.c` `unlock_once()` | one-shot boot unlock, runs before the command loop when the flag file exists |
| `main.c` `argmain` | `rebootCaps`, `rebootTo`, `pixelDiag`; `pixelPeek` uses the reserved buffer, size fallbacks and the JPEG screenshot fallback |
| `main.c` client loop | per-socket recv 5 s / send 20 s timeouts |
| `reboot_core.h` | hekate ini parsing + kip guard, Erista plain / payload reboot, Mariko RTC reboot reason |
