# SwitchKit.ps1 - PowerShell helpers for sys-botbase automation (Windows PowerShell 5.1+ / PowerShell 7). Dot-source it:
#   . .\tools\SwitchKit.ps1
# Provides:
#   Invoke-SwitchControl <args...>          runs tools/switch_control.py, returns the parsed JSON object
#   Get-SwitchScreen <jpg>                  'hbmenu' | 'picker' | 'home' | 'dark' | 'other'
#   Get-HomeState <jpg> [-TileIndex n]      'start' | 'ctrlreg' | 'home-selected' | 'home-unselected' | 'other'
#   Enter-SwitchLease / Exit-SwitchLease / Show-SwitchLease   one lease file per console, so agents never drive the same console at once
#   Write-SwitchAlert / Clear-SwitchAlert   ALERT file when a console is left in an unknown state
# Host: $env:SWITCH_HOST (or pass -SwitchHost). Console name for leases / alerts: $env:SWITCH_NAME, else the host.
# Classifier pixel rules are for 1280x720 sys-botbase JPEGs of the default (light) HOME theme. Check them against your own frames first.

$script:KitTools = $PSScriptRoot
$script:KitState = if ($env:SWITCH_KIT_STATE) { $env:SWITCH_KIT_STATE } else { Join-Path $env:LOCALAPPDATA 'switch-automation-kit' }
Add-Type -AssemblyName System.Drawing

function Get-KitPython {
   if (Get-Command py -ErrorAction SilentlyContinue) { return @('py', '-3') }
   if (Get-Command python3 -ErrorAction SilentlyContinue) { return @('python3') }
   return @('python')
}

function Get-SwitchName([string]$SwitchHost = '') {
   if ($env:SWITCH_NAME) { $n = $env:SWITCH_NAME } elseif ($SwitchHost) { $n = $SwitchHost } else { $n = $env:SWITCH_HOST }
   if (-not $n) { throw 'no console: set SWITCH_HOST (and optionally SWITCH_NAME)' }
   return ($n.ToLowerInvariant() -replace '[^a-z0-9_.-]', '_')
}

function Invoke-SwitchControl {
   # Usage: Invoke-SwitchControl info | screenshot --output x.jpg | click A | hold-click R A --duration-ms 2000 ...
   # Pass -SwitchHost first to override $env:SWITCH_HOST. Returns the JSON result ($null if the tool printed nothing).
   # Simple function on purpose: $args keeps tokens such as --output verbatim.
   $SwitchHost = ''; $Rest = @($args)
   if ($Rest.Count -ge 2 -and $Rest[0] -eq '-SwitchHost') { $SwitchHost = [string]$Rest[1]; $Rest = @($Rest | Select-Object -Skip 2) }
   $py = Get-KitPython
   $a = @()
   if ($py.Count -gt 1) { $a += $py[1..($py.Count - 1)] }
   $a += (Join-Path $script:KitTools 'switch_control.py')
   if ($SwitchHost) { $a += @('--host', $SwitchHost) }
   $a += $Rest
   $out = & $py[0] @a 2>$null
   if (-not $out) { return $null }
   try { return (($out | Select-Object -Last 1) | ConvertFrom-Json) } catch { return $null }
}

function Get-SwitchScreen([string]$Path) {
   # hbmenu: blue bottom band at y=712. picker: "Who is using the software?" sheet (mid-grey top, light sheet).
   # home: light top + light sheet. dark: crash dialog / black screen (mean of 4 probes < 80).
   $img = [System.Drawing.Bitmap]::FromFile((Resolve-Path $Path))
   try {
      function Lum($x, $y) { $c = $img.GetPixel($x, $y); ($c.R + $c.G + $c.B) / 3 }
      $blue = 0
      foreach ($x in 20, 300, 600, 900) { $c = $img.GetPixel($x, 712); if (($c.B - $c.R) -gt 50) { $blue++ } }
      $top = Lum 640 30; $mid = Lum 640 360; $bot = Lum 640 700
      $mean = ((Lum 640 30) + (Lum 40 360) + (Lum 1240 360) + (Lum 640 700)) / 4
      if ($blue -ge 3) { return 'hbmenu' }
      if ($mean -lt 80) { return 'dark' }
      if ($top -ge 90 -and $top -lt 195 -and $mid -gt 210 -and $bot -gt 210) { return 'picker' }
      if ($top -ge 195 -and $bot -gt 180) { return 'home' }
      return 'other'
   } finally { $img.Dispose() }
}

function Get-HomeState([string]$Path, [int]$TileIndex = 0) {
   # start:   "Press A" lock screen after boot (dark left column, light right side)
   # ctrlreg: "Press the same button three times" controller registration screen
   # home-selected: HOME menu with the cyan selection outline on game tile <TileIndex> (tiles at x = 107 + 270*i)
   $scr = Get-SwitchScreen $Path
   $img = [System.Drawing.Bitmap]::FromFile((Resolve-Path $Path))
   try {
      function L2($x, $y) { $c = $img.GetPixel($x, $y); ($c.R + $c.G + $c.B) / 3 }
      if ((L2 640 266) -lt 80 -and (L2 558 346) -lt 80 -and (L2 20 300) -gt 200 -and (L2 200 320) -gt 200 -and (L2 640 100) -gt 200) { return 'ctrlreg' }
      if ((L2 20 300) -lt 70 -and (L2 40 500) -lt 70 -and (L2 600 300) -gt 200) { return 'start' }
      if ($scr -ne 'home') { return 'other' }
      $xc = 107 + 270 * $TileIndex + 128
      for ($y = 183; $y -le 193; $y++) {
         $c = $img.GetPixel($xc, $y)
         if ($c.B -gt 150 -and $c.G -gt 170 -and $c.R -lt 120) { return 'home-selected' }
      }
      return 'home-unselected'
   } finally { $img.Dispose() }
}

# ---- leases: one JSON file per console under $env:SWITCH_KIT_STATE\locks (default %LOCALAPPDATA%\switch-automation-kit\locks).
# Point SWITCH_KIT_STATE at a shared folder when several machines / worktrees drive the same consoles.
function Get-SwitchOwner {
   if ($env:SWITCH_OWNER) { return $env:SWITCH_OWNER }
   if ($env:CLAUDE_CODE_SESSION_ID) { return "claude-$($env:CLAUDE_CODE_SESSION_ID)" }
   return "manual-$PID"
}
function Get-SwitchLeasePath([string]$SwitchHost = '') { Join-Path (Join-Path $script:KitState 'locks') ("$(Get-SwitchName $SwitchHost).lock") }
function Read-SwitchLease([string]$SwitchHost = '') {
   $p = Get-SwitchLeasePath $SwitchHost
   if (-not (Test-Path $p)) { return $null }
   try { return (Get-Content $p -Raw | ConvertFrom-Json) } catch { return $null }
}
function Test-SwitchLeaseActive($l) { return ($l -and ([datetime]$l.expires) -gt (Get-Date)) }
function Enter-SwitchLease([string]$Tag = 'session', [int]$LeaseMin = 30, [string]$SwitchHost = '', [switch]$Force) {
   $me = Get-SwitchOwner; $l = Read-SwitchLease $SwitchHost
   if ((Test-SwitchLeaseActive $l) -and $l.owner -ne $me) {
      if (-not $Force) { throw "console is leased by $($l.owner) (tag $($l.tag), until $($l.expires)); ask the owner / user, never -Force on your own" }
      Write-Warning "overriding lease held by $($l.owner)"
   }
   $p = Get-SwitchLeasePath $SwitchHost; New-Item -ItemType Directory -Force (Split-Path $p) | Out-Null
   $now = Get-Date
   [pscustomobject]@{ owner = $me; tag = $Tag; acquired = $now.ToString('o'); expires = $now.AddMinutes($LeaseMin).ToString('o') } |
      ConvertTo-Json | Set-Content $p -Encoding utf8
   "lease: $me until $($now.AddMinutes($LeaseMin).ToString('HH:mm'))"
}
function Exit-SwitchLease([string]$SwitchHost = '', [switch]$Force) {
   $l = Read-SwitchLease $SwitchHost
   if (-not $l) { return 'no lease held' }
   if ($l.owner -ne (Get-SwitchOwner) -and (Test-SwitchLeaseActive $l) -and -not $Force) { throw "lease is owned by $($l.owner)" }
   Remove-Item (Get-SwitchLeasePath $SwitchHost) -Force
   "lease released ($($l.owner))"
}
function Show-SwitchLease([string]$SwitchHost = '') {
   $l = Read-SwitchLease $SwitchHost
   if (-not $l) { return 'free' }
   $state = if (Test-SwitchLeaseActive $l) { 'ACTIVE' } else { 'expired' }
   "$state lease: $($l.owner), tag $($l.tag), until $($l.expires)"
}

# ---- ALERT file: a failed recovery leaves <state>\ALERT_<console>.txt; agents must not book the console until a human clears it.
function Get-SwitchAlertPath([string]$SwitchHost = '') { Join-Path $script:KitState ("ALERT_$(Get-SwitchName $SwitchHost).txt") }
function Write-SwitchAlert([string]$Reason, [string]$SwitchHost = '', [string]$Frames = '') {
   $f = Get-SwitchAlertPath $SwitchHost; New-Item -ItemType Directory -Force (Split-Path $f) | Out-Null
   "ALERT $(Get-SwitchName $SwitchHost) $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')`r`nreason: $Reason`r`nframes: $Frames`r`nThe console may be asleep or on an unknown screen. Do not use it until a human clears this file.`r`n" |
      Set-Content -Path $f -Encoding ascii
   "ALERT written: $f"
}
function Clear-SwitchAlert([string]$SwitchHost = '') { $f = Get-SwitchAlertPath $SwitchHost; if (Test-Path $f) { Remove-Item $f -Force; "ALERT cleared: $f" } }
