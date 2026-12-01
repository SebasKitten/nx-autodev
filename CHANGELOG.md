# Changelog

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
