# Roadmap

## Next
- Classifier rules for the `error` class measured on Basic Black and on an Erista (measured on a Mariko, Basic White so far; the applet is black in both themes).
- `focus` measured for Sleep (operator POWER press) and for applets a title launches itself (controller 0x1003, swkbd, error applet with the title alive).
- Macro recording verified with a human on a physical controller (the virtual-controller path is verified).

## Done
- 0.7.0: `focus` command (console state: pdm focus events + library-applet processes) decides `dialog` in `screen`; image classifier only as fallback; `swkit focus`. Device-tested on both consoles (GV2 HUD, HOME, NetLoader). Hold-POWER overlay and title-launched applets not measured.
- 0.8.0: `audioStream` (grc:d game audio, Begin-once guard across kit reloads, reader core/prio configurable, sender thread), `swkit audio`, `clip --audio`. Mock-tested only; device validation pending (needs a forwarder with NACP VideoCapture on).
- 0.6.10: in-game HUD (Gridmap v2) no longer classified as `dialog` (panel-edge rule + fixture).
- 0.6.9: automatic HOME LED (transfer / commands / app running), `led attention` for operator actions, build renamed to nx-autodev; `do` files device-tested.
- 0.6.8: psm battery voltage (raw fuel gauge opt-in), `launch --title`, `screen --settle`, busy no longer reported as stock.
- 0.6.0: watchdog, folder `get`, `tail -f`, `clip` (MP4), `settings` (Auto-Sleep), MCP server, faster Screen Lock unlock.
- 0.5.2: `rm` deletes empty folders.
- 0.5.1: review cleanup, stock support dropped, streamed downloads of any size, uploads up to 1 TiB, spaces in paths, sync manifest, 2.4 ms commands.
- 0.5.0: `doctor`, crash capture + symbolization in `run`, telemetry (`perf`, `run --perf-every`, overhead measured within noise), `wake`, launch counter + `run --reboot-after`, input macros (play / record), `--console a,b` fan-out.
- 0.4.6: Screen Lock (`lock3`) unlock with ZR ×3, both themes; `picker` and `lock3` rules from real frames.
- 0.4.x: reboot planner and guards, multi-console stdio mux, on-console `launchTile`.
- 0.3.0: latency, on-console screen grid, binary screenshots, sysinfo, SD files, swkit CLI, verified auto-unlock (see CHANGELOG).
- Finding: a sysmodule cannot start applications on HOS 10+ (`ns:dev` launch removed, `pgl` bypasses `am`); launching stays on-console via title override.
- Finding: the capture service's raw stream is refused on retail units (rc 0x668ce), so screenshots stay JPEG.
