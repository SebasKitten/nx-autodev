# switch-recover.ps1 - make screenshots work again when sys-botbase answers `info` but `pixelPeek` returns nothing.
# Usual cause: a library applet (hbmenu, album, profile picker) is in front; the capture service returns no frame there.
#   powershell -NoProfile -ExecutionPolicy Bypass -File tools\switch-recover.ps1 -SwitchHost <ip> [-Tries 4] [-DryRun]
# Sequence, each step followed by up to <Tries> screenshot polls; stops at the first good frame:
#   no game running: PLUS (leave hbmenu), B, B (back out of album / picker), HOME
#   a game running:  HOME
# PLUS, B and HOME are harmless on the HOME menu. Never A, never D-pad.
# Exit: 0 capture works | 1 still failing | 2 no sys-botbase
param([string]$SwitchHost = $env:SWITCH_HOST, [int]$Tries = 4, [int]$PollSec = 2, [switch]$DryRun)
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\SwitchKit.ps1"
if (-not $SwitchHost) { 'no host: pass -SwitchHost or set SWITCH_HOST'; exit 2 }
$tmp = Join-Path $script:KitState 'recover'; New-Item -ItemType Directory -Force $tmp | Out-Null
function Test-Capture { $f = Join-Path $tmp "probe.jpg"; $r = Invoke-SwitchControl -SwitchHost $SwitchHost screenshot --output $f --overwrite; return ($r -and $r.ok) }

$info = Invoke-SwitchControl -SwitchHost $SwitchHost --timeout 8 info
if (-not ($info -and $info.ok)) { 'sys-botbase does not answer'; exit 2 }
$steps = if ($info.title_id) { @('HOME') } else { @('PLUS', 'B', 'B', 'HOME') }
if ($DryRun) { "plan (title $($info.title_id)): capture check, then $($steps -join ', ') with $Tries polls each"; exit 0 }
Enter-SwitchLease -Tag 'recover' -LeaseMin 5 -SwitchHost $SwitchHost
try {
   if (Test-Capture) { 'capture already works'; exit 0 }
   foreach ($b in $steps) {
      $null = Invoke-SwitchControl -SwitchHost $SwitchHost click $b; "pressed $b"
      for ($t = 0; $t -lt $Tries; $t++) { Start-Sleep $PollSec; if (Test-Capture) { "capture works after $b"; exit 0 } }
   }
   'capture still failing: check the screen by hand, or reboot (tools\switch-reboot.ps1)'
   exit 1
} finally { Exit-SwitchLease -SwitchHost $SwitchHost | Out-Null }
