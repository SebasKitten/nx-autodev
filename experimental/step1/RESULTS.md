# Step 1 results (2026-12-01, Erista, HOS 22.5, Atmosphère)

Build: `experimental/step1/exefs.nsp` (SHA-256 `4BDDA0093958B5289672BBFA50931DEAE40244B8B55341F582DEB0574E01394D`) = 0.2.0 + `screen_ext.h`.
Probe: `python tools/probe_screen.py --out <dir> --reps 3` on the HOME menu.

| Command | Result | Median round trip |
|---|---|---|
| getVersion | `2.5` | 98 ms |
| pixelPeek (hex) | OK, 129 KB JPEG | 198 ms |
| pixelPeekBin | OK, valid JPEG | 213 ms |
| rawProbe (all layer stacks 0..10, chunk 512000 / 65536) | **refused: open rc `0x668ce`** in ~16 µs | — |
| pixelAt / screenGrid | refused (same rc, they open the raw stream) | — |

pixelDiag after the run: heap used 1 274 704 B, free 72 480 B, no capture failures.
Normal commands after install (info, screenshot, click B) work; HOME unchanged.

## Findings
1. **The raw screen stream (`capsscOpenRawScreenShotReadStream`) is unavailable**: `0x668ce` is the caps:sc "debug mode required" result. `capsscCaptureForDebug` (JPEG) works on the same console, the raw stream does not. Raw pixels from the capture service are therefore not an option on retail units without a debug-mode setting.
2. **pixelPeekBin is not faster at HOME-sized frames.** Round trips are dominated by the sysmodule's main loop (`mainLoopSleepTime = 50` ms per poll iteration, plus the reply flush on the next line), not by the transfer size. Binary should matter more for large in-game frames (250–300 KB) and when the loop sleep is lowered (`configure mainLoopSleepTime`).
3. **Rename transition**: the first reboot from a 0.1.x/reboot15 sysmodule into 0.2.0+ skips the one-shot unlock (old build writes the flag to its old folder, new build reads `config/switch-autodev-kit/`). One-time effect; the reboot script's A fallback handled it.
4. **Classifier bug**: the boot "Start" screen (left column with a red eShop tile) was classified `home-unselected` by `Get-HomeState`, because one probe point lands on the red tile. Fix in 0.3.0 together with the new classification.

## Consequences for 0.3.0
- Screen classification on the console: decode the JPEG from `capsscCaptureForDebug` **DC-only** (one value per 8×8 block → 160×90 image, no IDCT, small tables, a few KB of RAM) and serve `pixelAt` (block colour) / `screenGrid` / `screenHash` from that. Same API as planned, approximate to 8 px.
- PC side: agents read the JPEG directly; scripts use the console's grid.
- Try lowering `mainLoopSleepTime` (e.g. 10 ms) and measure latency vs. CPU / input timing impact.
