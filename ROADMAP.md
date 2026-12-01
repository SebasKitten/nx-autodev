# Roadmap

## 0.3.0 (planned)

### Sysmodule
- **Screen classification on the console** (step 1 result: the raw stream is refused with rc 0x668ce on retail units, see experimental/step1/RESULTS.md): DC-only JPEG decode of the debug capture (160x90 block colours) serving the commands below. Originally planned: raw screen access via the capture service's raw read stream (`capsscOpenRawScreenShotReadStream` / `capsscReadRawScreenShotReadStream`), read in chunks so it fits the 2 MiB heap:
  - `pixelAt x y [x y ...]` → `RRGGBB` per point
  - `screenGrid W H` → downscaled RGB grid (binary, e.g. 64×36 ≈ 7 KB)
  - `screenHash` → perceptual hash for "changed?" / "matches reference?" checks
  - First step: measure firmware support (HOS 22.5), speed and heap use on one console before building on it.
- `pixelPeekBin`: JPEG as length-prefixed binary instead of hex (half the transfer). `pixelPeek` stays for stock clients.
- `sysinfo`: firmware / Atmosphère version, docked or handheld, battery, temperature, free memory.
- `launchTitle <tid>` / `closeApp` / `launchHbmenu`: replace R+A and HOME→X→A button sequences.
- Small SD file access: `fileGet` / `filePut` / `fileList` (logs, assets, configs without an FTP homebrew).
- `crashReports`: list / fetch new Atmosphère crash reports.
- **Unlock rework (lock screen on or off):**
  - Test on a console whether a button with no HOME-menu function (ZR, else ZL) unlocks both the single-press start screen and the "press the same button three times" lock screen, at boot and after wake, and that ZR×3 on HOME does nothing.
  - If it does: unlock = ZR×3 (~250 ms apart), then confirm HOME with `pixelAt`; no A presses, no lock-setting option.
  - If not: classify start / lock / HOME with `pixelAt` and press A once or A×3 accordingly.
  - Needs a lock-screen reference capture from each console.

### PC: one Python CLI `swkit` (standard library only, JSON output, fixed exit codes)
- `info`, `shot` (binary JPEG), `press` / `hold` / `stick` / `touch`, `reboot` (+ back to HOME), `recover`, `wait-for` (pixel rule / reference grid / log line), `lease`, `sysinfo`.
- `run app.nro`: HOME → hbmenu (title override) → NetLoader → `nxlink -s` → per-run log + timed screenshots → clean exit.
- `consoles.json`: console name → address, hekate reboot entry, kip match, launch tile.
- Screen classification from `pixelAt` / `screenGrid` (no image library); Pillow optional for PNG/crops.
- Remove the PowerShell scripts.

### Later
- MCP server wrapper (`switch_screenshot`, `switch_press`, ... as agent tools).
- Input record / replay with timing for repeatable UI tests.

### Device testing
One short test per new command, OLED first, under a lease, booked through the console owner. 0.2.0 (renamed unlock folder) gets its first hardware run in the same batch.
