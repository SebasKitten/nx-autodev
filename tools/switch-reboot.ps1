# switch-reboot.ps1 - remote reboot through sys-botbase `rebootTo`, then bring the console back to HOME and verify it.
#   powershell -NoProfile -ExecutionPolicy Bypass -File tools\switch-reboot.ps1 -SwitchHost <ip> [-Entry n -List 0|1] [-DryRun]
# Steps: lease -> refuse if a game runs -> sbreboot caps -> rebootTo (confirmed by connection loss + uptime reset)
#        -> wait for sys-botbase -> screenshot loop until HOME (the sysmodule's one-shot unlock presses A on the "Press A" screen;
#           this script presses A ONLY on frames classified 'start', does one A x3 cycle on the controller-registration
#           screen, hold-clicks R+A on the profile picker, and presses HOME to wake a dark screen).
# Never presses A on HOME (that launches the selected tile) and never uses the D-pad.
# Exit: 0 HOME reached | 2 no sys-botbase / no rebootTo | 3 a game is running | 5 aborted / no reboot | 6 console did not come back
#       | 7 back but not on HOME (ALERT written) | 8 uptime did not reset (crash / blip) | 10 kip guard refused
param(
   [string]$SwitchHost = $env:SWITCH_HOST,
   [int]$Entry = 0, [int]$List = 0, [string]$KipMatch = '', [ValidateSet('', 'erista', 'mariko')][string]$Hw = '',
   [switch]$DryRun, [switch]$NoUnlock, [switch]$Payload,
   [int]$TileIndex = 0, [switch]$AnyHome,          # success = HOME with tile <TileIndex> selected, or any HOME with -AnyHome
   [int]$BackTimeoutSec = 240, [int]$HomeTimeoutSec = 240,
   [string]$OutDir = ''
)
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\SwitchKit.ps1"
if (-not $SwitchHost) { 'no host: pass -SwitchHost or set SWITCH_HOST'; exit 2 }
if (-not $OutDir) { $OutDir = Join-Path $script:KitState ("reboot-$(Get-SwitchName $SwitchHost)-$(Get-Date -Format 'yyyyMMdd-HHmmss')") }
New-Item -ItemType Directory -Force $OutDir | Out-Null
$py = Get-KitPython
function Invoke-SbReboot([string[]]$A) { $x = @(); if ($py.Count -gt 1) { $x += $py[1..($py.Count - 1)] }; $x += (Join-Path $PSScriptRoot 'sbreboot.py'); $x += @('--host', $SwitchHost) + $A; & $py[0] @x | Out-Host; return $LASTEXITCODE }
function Test-Info { $r = Invoke-SwitchControl -SwitchHost $SwitchHost --timeout 8 info; return ($r -and $r.ok) }

Enter-SwitchLease -Tag 'reboot' -LeaseMin 20 -SwitchHost $SwitchHost
try {
   $info = Invoke-SwitchControl -SwitchHost $SwitchHost --timeout 8 info
   if (-not ($info -and $info.ok)) { 'sys-botbase does not answer'; exit 2 }
   if ($info.title_id) { "a game is running ($($info.title_id)); close it first"; exit 3 }
   $caps = Invoke-SbReboot @('caps'); if ($caps -ne 0) { 'this sys-botbase has no rebootTo (stock build?)'; exit 2 }

   $ra = @('reboot', '--entry', "$Entry", '--list', "$List")
   if ($DryRun) { $ra += '--dry' }; if ($NoUnlock) { $ra += '--nounlock' }; if ($Payload) { $ra += '--payload' }
   if ($KipMatch) { $ra += @('--kipmatch', $KipMatch) }; if ($Hw) { $ra += @('--hw', $Hw) }
   $rc = Invoke-SbReboot $ra
   if ($DryRun -or $rc -ne 0) { if ($rc -eq 7) { exit 5 }; exit $rc }

   $t1 = Get-Date; $up = $false
   while (((Get-Date) - $t1).TotalSeconds -lt $BackTimeoutSec) { if (Test-Info) { $up = $true; break }; Start-Sleep 3 }
   if (-not $up) { Write-SwitchAlert "no sys-botbase answer within $BackTimeoutSec s after reboot" $SwitchHost $OutDir; exit 6 }
   "sys-botbase answers again after $([int]((Get-Date) - $t1).TotalSeconds) s"

   $unlockArmed = -not $NoUnlock
   $st = 'none'; $sc = 'none'; $startT = $null; $startA = 0; $lastA = $null; $ctrlregDone = $false; $picker = 0; $homeN = 0; $lastHome = $null; $i = 0
   $tS = Get-Date
   while (((Get-Date) - $tS).TotalSeconds -lt $HomeTimeoutSec) {
      $el = ((Get-Date) - $tS).TotalSeconds
      # A only on a 'start' frame. With the unlock armed, give the sysmodule 8 s of visible start screen first (and 45 s overall).
      if ($st -eq 'start') { if (-not $startT) { $startT = Get-Date } } else { $startT = $null }
      $waitStart = if ($unlockArmed -and $el -lt 45) { 8 } else { 0 }
      if ($st -eq 'start' -and $startT -and ((Get-Date) - $startT).TotalSeconds -ge $waitStart -and $startA -lt 8 -and (-not $lastA -or ((Get-Date) - $lastA).TotalSeconds -ge 3)) {
         $null = Invoke-SwitchControl -SwitchHost $SwitchHost click A; $startA++; $lastA = Get-Date; "start screen: pressed A ($startA/8)"; Start-Sleep -Milliseconds 700
      }
      $jpg = Join-Path $OutDir "frame-$i.jpg"; $i++
      $null = Invoke-SwitchControl -SwitchHost $SwitchHost screenshot --output $jpg
      if (Test-Path $jpg) {
         $st = Get-HomeState $jpg $TileIndex; $sc = Get-SwitchScreen $jpg
         $named = Join-Path $OutDir "frame-$($i - 1)-$st-$sc.jpg"; Move-Item -Force $jpg $named
         "frame $($i - 1) (+$([int]$el) s): $st / $sc"
         if ($st -eq 'home-selected' -or ($AnyHome -and $st -eq 'home-unselected')) { break }
         if ($st -eq 'home-unselected') { "HOME reached but tile $TileIndex is not selected: stopping (no blind D-pad)"; break }
         if ($st -eq 'ctrlreg') {
            if ($ctrlregDone) { 'controller-registration screen again after one A x3 cycle: stopping'; break }
            for ($k = 0; $k -lt 3; $k++) { $null = Invoke-SwitchControl -SwitchHost $SwitchHost click A; Start-Sleep -Milliseconds 300 }
            $ctrlregDone = $true; 'controller registration: pressed A x3'; Start-Sleep 4; continue
         }
      } else { $st = 'none'; $sc = 'none' }
      if ($st -eq 'other' -and $sc -eq 'picker' -and $picker -lt 3) {
         $null = Invoke-SwitchControl -SwitchHost $SwitchHost hold-click R A --duration-ms 2000; $picker++; "profile picker: hold-click R A ($picker/3)"; Start-Sleep 4; continue
      }
      if ($st -in @('none', 'other') -and $sc -ne 'picker' -and $el -ge 25 -and $homeN -lt 5 -and (-not $lastHome -or ((Get-Date) - $lastHome).TotalSeconds -ge 20) -and (Test-Info)) {
         $null = Invoke-SwitchControl -SwitchHost $SwitchHost click HOME; $homeN++; $lastHome = Get-Date; "no usable frame: pressed HOME ($homeN/5) to wake"; Start-Sleep 5; continue
      }
      Start-Sleep 2
   }
   if ($st -eq 'home-selected' -or ($AnyHome -and $st -eq 'home-unselected')) { Clear-SwitchAlert $SwitchHost | Out-Null; "HOME reached; frames in $OutDir"; exit 0 }
   Write-SwitchAlert "back but screen is '$st/$sc' after $startA A / $homeN HOME presses" $SwitchHost $OutDir
   exit 7
} finally { Exit-SwitchLease -SwitchHost $SwitchHost | Out-Null }
