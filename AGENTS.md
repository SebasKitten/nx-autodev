# AGENTS.md: driving a Switch with this kit

Read this before sending anything to a console. Setup, architecture and the dev loop: [docs/AUTOMATION_GUIDE.md](docs/AUTOMATION_GUIDE.md). Commands and protocol: [README.md](README.md).

## Basics
- One CLI: `python tools/swkit.py [--console NAME | --host IP] <command>`. Every call prints ONE JSON object; check `ok` and the exit code (0 ok, 1 error, 2 usage, 3 busy, 4 timeout, 5 refused, 9 unreachable, 10 reboot guard refused, 11 not on HOME after a reboot; reboot codes in README).
- Several consoles: each has its own `consoles.json` name, lease and ALERT file; always pass `--console NAME`. Parallel `swkit run` on several consoles is fine: app output goes through one shared listener (`swkit mux`) into each run's own `stdio.log`. Don't start your own `nxlink -s` next to it (it would take port 28771).
- Never hardcode addresses or tokens in scripts or commits: use `consoles.json` names (git-ignored), `SWITCH_HOST`, `SWITCH_TOKEN`. Exit 5 with "requires a token" = the console has one; ask the user for it.
- `swkit info` first. `"kit": true` = this sysmodule (fast grid, files, reboot). `false` = stock sys-botbase: input, screenshots and screen recognition still work (slower), no files / reboot / sysinfo.

## Loop: observe -> act -> verify
1. `swkit info` — console reachable? `alert` false? `lease` free or yours? (`swkit doctor` once per session: every `fail` / `warn` has a `fix`; report `fail` items to the user.)
2. `swkit lease take --tag <run>` for anything longer than a single command.
3. `swkit screen` — decide from the class (`home`+`tile`, `hbmenu`, `dialog`, `error` (crash dialog), `start`, `lock3`, `picker`, `dark`, `other`; HOME / start / dialog work in both Basic White and Basic Black) and, when unsure, from `swkit shot x.jpg` (look at the image).
4. Act with one input (`press`, `stick`, `touch`).
5. Verify with `swkit wait --change` / `--screen X` or a new `screen` / `shot`. `"ok": true` on an input only means sys-botbase processed it.
6. `swkit lease release` when done.

## Hard rules
- **Never press A on HOME without a fresh frame showing the selected tile.** A on HOME launches it. No blind D-pad navigation on HOME.
- Unlock the start screen with ZR (any button works; ZR is harmless on HOME and in dialogs). A only on dialogs you have seen or inside your own app. Profile picker -> `press A --with-held R --hold 2000`.
- Close titles with `swkit close` (it verifies the close dialog), never HOME -> X -> A blind.
- Respect leases: exit 3 means someone else drives the console. Never `--ignore-lease` / `lease take --force` without the user's OK.
- An ALERT file (exit 3, `alert: true`) means a recovery failed: stop and ask a human. Don't clear it yourself unless the user says so.
- No memory peek/poke (disabled unless the user created `config/nx-autodev/allow_memory`); don't enable it. No `--force` writes (system folders, boot files, `config/nx-autodev/`) except a sysmodule update or setting the user asked for; no `--force` reads of `Nintendo/`, `emummc/`, `backup/` unless asked.
- New console: run `swkit --host IP setup` first. If its JSON has a `question`, ask the user (show the entries) and rerun with `--entry N`; report `warnings` to the user. Save with `setup --save NAME`. Never invent a `kipmatch`: set it only when the user wants a kip (e.g. an overclock kip) enforced.
- Reboot only after `swkit reboot ... --dry` showed the right entry and `GUARD ok`. Exit 10 = a guard refused (wrong NAND, stock entry, missing kip, Erista reboot chain): report it, don't override with `--nand-any` / `--chain-ok` without the user's OK.
- Don't poll faster than needed (a screen check costs ~50-150 ms); don't retry a failing command in a loop. Keep at most 3 connections per console (the sysmodule drops the least recently active one) and close a connection when it reads EOF. After two failures change approach or report.
- Keep evidence: `swkit run` writes a run folder (stdio log, screenshots); keep it with the run's tag.

## Launch your homebrew
```
swkit run build/app.nro --shot-every 10 --timeout 300
```
`swkit launch` (nx-autodev 0.4.1+) does only the launch step on the console: it refuses without pressing anything unless HOME shows the launch tile selected. `run` refuses (exit 5) unless the console is on hbmenu, or on HOME with the configured launch tile selected (`tile` in consoles.json); `--close` lets it close a running title first. It then does R+A (title override) -> hbmenu -> Y (NetLoader, verified) -> `nxlink -s`. Needs devkitPro `nxlink` (PATH, `$DEVKITPRO`, or `NXLINK`).

A crash ends the run with exit 1 and `crash.backtrace` (symbolized from the `.elf` next to the `.nro`, or `--elf`); the crash dialog is already closed. Report the backtrace; don't rerun the same build hoping it passes. `--perf-every 1` adds clocks / temperatures / battery to the run (measured overhead within noise). Long batches: `--reboot-after 60`.
On several consoles at once: `swkit --console a,b run ...` (one JSON, `results` per console).

## Files and crashes
`swkit sync build/sd switch/myapp` (only changed files), `swkit put build/data.bin switch/myapp/`, `swkit get switch/myapp/log.txt .`, `swkit crashes --fetch crash/` + `swkit symbolize REPORT --elf app.elf` for a crash outside `run`.

## Input macros
`swkit macro play steps.txt` replays a fixed input sequence (format in README); it releases everything at the end. Same hard rules as single inputs: a macro must start with a `screen CLASS` check, and never contain A on HOME. `macro record` only records what a human does on the console.

## Reboot and recovery
- `swkit reboot --dry`, then `swkit reboot`: exit 0 = confirmed by uptime reset and HOME reached.
- Screenshot fails but `info` works -> `swkit recover`.
- `dark` screen -> `swkit wake` (`--unlock` also passes Start / Screen Lock). Crash dialog (`error`) -> `swkit wake` or `swkit press A`.
- Stuck, or many launches since boot (`doctor` / `sysinfo` `launches`; R+A failures start around 80-180 on HOS 22.x) -> `swkit reboot`.
- `swkit reboot` exit 6 / 7 / 11, or exit 9 that persists -> stop and ask a human.

## Offline
Test scripts against `python tools/mock_botbase.py --port 16000 [--stock] [--jpeg frame.jpg]` with `--host 127.0.0.1 --port 16000`.
