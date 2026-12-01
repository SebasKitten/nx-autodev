# AGENTS.md: driving a Switch with this kit

Read this before sending anything to a console. Full background, setup and the build/deploy loop: [docs/AUTOMATION_GUIDE.md](docs/AUTOMATION_GUIDE.md). Protocol and reboot details: [README.md](README.md).

## Setup you can assume (verify, don't guess)
- Console runs Atmosphère + hekate + this sys-botbase build (TCP 6000). `python tools/sbreboot.py caps` succeeding proves the build.
- `SWITCH_HOST` holds the console address (never hardcode one in scripts or commits).
- Python 3 standard library only; PowerShell helpers in `tools/SwitchKit.ps1`.

## Workflow: connect → info → screenshot → act → verify
1. **Connect**: `python tools/switch_control.py info`. No answer = console asleep/offline; stop and report, don't loop.
2. **Check state**: no `ALERT_<console>.txt` in the kit state folder; lease free (`Show-SwitchLease`), then take it (`Enter-SwitchLease -Tag <run>`).
3. **Look**: `screenshot --output <run>/<n>.jpg`. Decide from the image (or `Get-SwitchScreen` / `Get-HomeState`), not from assumptions.
4. **Act**: one input at a time.
5. **Verify**: new screenshot (and `info` for title changes). `"ok": true` only means sys-botbase processed the command; there is no HID acknowledgement.
6. **Release** the lease when done.

## Hard rules
- **Never press A on HOME without a fresh screenshot showing what is selected.** A on HOME launches the selected tile. Same for D-pad navigation on HOME: don't do it blind.
- A only on a frame classified as the start screen, a dialog you have seen, or inside your own app.
- Profile picker → `hold-click R A --duration-ms 2000` (keeps the hbmenu override), not plain A.
- Close a title only on purpose: HOME → X → screenshot shows the close dialog → A.
- Never use another owner's console: respect active leases, never `-Force` one without the user's OK. One agent drives one console at a time.
- Never write, poke or dump game memory; these tools don't expose it, don't add it.
- Reboot only with `rebootTo ... dry` checked first for that hekate entry. Never edit hekate configs or the SD layout outside your task.
- Don't poll faster than one screenshot every ~2 s; don't retry the same failing command in a loop. After two failures, change approach or report.
- Keep every run's evidence: unique tag, its own folder with nxlink log, screenshots, `--log` JSONL.

## Launch your homebrew
HOME with the launch game tile selected (verified) → `hold-click R A --duration-ms 2000` → screenshot shows hbmenu → `click Y` (NetLoader) → `nxlink -a $SWITCH_HOST -s app.nro > <run>/nxlink.log`. See guide §5.

## Reboot and verify
```
python tools/sbreboot.py reboot --entry <n> --list <l> --dry     # read the plan + GUARD line
powershell -File tools/switch-reboot.ps1 -Entry <n> -List <l>     # reboot, back to HOME, exit 0 = verified
```
A reboot counts only when `sbreboot.py` exits 0: the command's connection died **and** `rebootCaps` uptime reset. Exit 8 = connection lost without uptime reset (crash/blip, not a reboot). Erista: `-Entry 0` = plain reboot. Mariko: entry required, must load the OC kip (`-KipMatch`).

## Recovery ladder
1. Screenshot fails but `info` works → `tools/switch-recover.ps1` (PLUS, B, B, HOME; HOME only if a game runs).
2. Crash dialog seen → `click A`.
3. Stuck, or many launches since boot (launch failures start after ~80–180 R+A launches on HOS 22.x) → `switch-reboot.ps1`.
4. `switch-reboot.ps1` exit 7 (ALERT written) or console unreachable → stop and ask a human. Do not keep pressing buttons.

## Exit codes to act on
| Tool | Code | Action |
|---|---|---|
| switch_control.py | 1 | read `error`; connection errors → check console is awake |
| sbreboot.py reboot | 10 | kip guard refused: wrong entry or `kipmatch` |
| sbreboot.py reboot | 5 / 7 | no reboot happened; read the printed reason |
| sbreboot.py reboot | 6 / 8 | console not back / not a real reboot: check by screenshot, then ask |
| switch-reboot.ps1 | 3 | a game runs; close it deliberately first |
| switch-reboot.ps1 | 7 | not on HOME; ALERT written; ask a human |
| switch-recover.ps1 | 1 | capture still broken; screenshot impossible, consider reboot |

## Offline
Test scripts against `tools/mock_botbase.py` (`SWITCH_HOST=127.0.0.1`, `SWITCH_PORT=<port>`) before touching hardware.
