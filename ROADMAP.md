# Roadmap

## Next
- **Unlock rework for the HOME lock**: test on a console whether a button with no HOME function (ZR, else ZL) unlocks both the start screen and the "press the same button three times" screen (at boot and after wake), and that ZR×3 on HOME does nothing. If yes: unlock = ZR×3 then confirm HOME, no A presses. Needs lock-screen reference frames.
- Verify the `picker` and `lock3` classifier rules on real frames (none captured yet).
- `launchTitle <tid>` / `launchHbmenu` from the sysmodule to replace the R+A title-override sequence.
- MCP server wrapper around swkit (`switch_screen`, `switch_press`, ... as agent tools).
- Input record / replay with timing for repeatable UI tests.
- Optional dark-theme rules for the classifier.

## Done
- 0.3.0: latency, on-console screen grid, binary screenshots, sysinfo, SD files, swkit CLI, verified auto-unlock (see CHANGELOG).
- Step 1 finding: the capture service's raw stream is refused on retail units (rc 0x668ce); see `experimental/step1/RESULTS.md`.
