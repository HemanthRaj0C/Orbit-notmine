<#
.SYNOPSIS
  Install Orbit for the current Windows user (no administrator rights needed).

.DESCRIPTION
  .\install.ps1              venv + requirements, "Orbit" and "Orbit Tray" logon tasks
                             (Task Scheduler, run as you, at logon), an orbit.cmd command on
                             your PATH, then starts both. The daemon runs in SHADOW mode
                             (observe and log only) unless you pass -Live.
  .\install.ps1 -Live        default the daemon to live mode. Windows enforcement (EcoQoS +
                             below-normal priority) additionally needs
                             `enforcer: windows: enabled: true` in config.yaml.
  .\install.ps1 -NoTray      no tray task.
  .\install.ps1 -Uninstall   stop the daemon gracefully, undo every restriction (--cleanup),
                             remove the tasks, the orbit.cmd command and its PATH entry.
                             Your data stays in %LOCALAPPDATA%\Orbit (delete it to erase history).

  If Task Scheduler refuses the logon task (some managed PCs), the installer falls back to a
  per-user Run entry (HKCU\Software\Microsoft\Windows\CurrentVersion\Run).
#>
[CmdletBinding()]
param(
    [switch] $Uninstall,
    [switch] $Live,
    [switch] $NoTray
)

# Native tools report through $LASTEXITCODE; "Stop" would turn their stderr into errors (PS 5.1).
$ErrorActionPreference = "Continue"
$Root = $PSScriptRoot
$Venv = Join-Path $Root ".venv"
$Py = Join-Path $Venv "Scripts\python.exe"
$Pyw = Join-Path $Venv "Scripts\pythonw.exe"
$RuntimeDir = if ($env:ORBIT_RUNTIME_DIR) { $env:ORBIT_RUNTIME_DIR } else { Join-Path $env:LOCALAPPDATA "Orbit" }
$Db = Join-Path $RuntimeDir "orbit.db"
$BinDir = Join-Path $RuntimeDir "bin"
$Shim = Join-Path $BinDir "orbit.cmd"
$Daemon = Join-Path $Root "tools\orbit_daemon.py"
$Tray = Join-Path $Root "cli\tray.py"
$Cli = Join-Path $Root "cli\__init__.py"
$DaemonTask = "Orbit"
$TrayTask = "Orbit Tray"
$RunKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
$User = if ($env:USERDOMAIN) { "$env:USERDOMAIN\$env:USERNAME" } else { $env:USERNAME }

function Step($n, $m) { Write-Host "`n[$n] $m" -ForegroundColor Cyan }
function Ok($m)   { Write-Host "  + $m" -ForegroundColor Green }
function Info($m) { Write-Host "  > $m" }
function Warn($m) { Write-Host "  ! $m" -ForegroundColor Yellow }
function Fail($m) { Write-Host "  x $m" -ForegroundColor Red; exit 1 }

function Remove-Task([string] $name) {
    & schtasks.exe /Query /TN $name 2>$null | Out-Null
    if ($LASTEXITCODE -eq 0) {
        & schtasks.exe /End /TN $name 2>$null | Out-Null
        & schtasks.exe /Delete /TN $name /F 2>$null | Out-Null
        if ($LASTEXITCODE -eq 0) { Ok "Removed task '$name'." } else { Warn "Could not remove task '$name'." }
    }
    if (Get-ItemProperty -Path $RunKey -Name $name -ErrorAction SilentlyContinue) {
        Remove-ItemProperty -Path $RunKey -Name $name -ErrorAction SilentlyContinue
        Ok "Removed the '$name' logon entry."
    }
}

function Set-UserPath([string] $dir, [switch] $Remove) {
    $cur = [Environment]::GetEnvironmentVariable("Path", "User")
    $parts = @(if ($cur) { $cur -split ";" | Where-Object { $_ -and ($_.TrimEnd("\") -ne $dir.TrimEnd("\")) } })
    if (-not $Remove) { $parts += $dir }
    $new = ($parts -join ";")
    if ($new -ne $cur) { [Environment]::SetEnvironmentVariable("Path", $new, "User") }
    # Also this PowerShell session (env vars are per process), so 'orbit' works right away here.
    $sess = @($env:Path -split ";" | Where-Object { $_ -and ($_.TrimEnd("\") -ne $dir.TrimEnd("\")) })
    if (-not $Remove) { $sess += $dir }
    $env:Path = ($sess -join ";")
}

function Register-LogonTask([string] $name, [string] $arguments, [string] $description) {
    try {
        $action = New-ScheduledTaskAction -Execute $Pyw -Argument $arguments -WorkingDirectory $Root
        $trigger = New-ScheduledTaskTrigger -AtLogOn -User $User
        $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
            -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew `
            -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -Priority 7
        $principal = New-ScheduledTaskPrincipal -UserId $User -LogonType Interactive -RunLevel Limited
        Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings `
            -Principal $principal -Description $description -Force -ErrorAction Stop | Out-Null
        Ok "Logon task '$name' registered."
        return $true
    } catch {
        Warn "Task Scheduler refused '$name' ($($_.Exception.Message)); using a per-user Run entry instead."
        New-Item -Path $RunKey -Force | Out-Null
        Set-ItemProperty -Path $RunKey -Name $name -Value "`"$Pyw`" $arguments"
        Ok "Logon entry '$name' added (HKCU Run)."
        return $false
    }
}

function Start-Logon([string] $name, [string] $arguments) {
    & schtasks.exe /Query /TN $name 2>$null | Out-Null
    if ($LASTEXITCODE -eq 0) {
        & schtasks.exe /Run /TN $name | Out-Null
    } else {
        Start-Process -FilePath $Pyw -ArgumentList $arguments -WorkingDirectory $Root -WindowStyle Hidden
    }
}

# ── Uninstall ─────────────────────────────────────────────────────────────────
if ($Uninstall) {
    Step 1 "Stopping Orbit and undoing its restrictions"
    if (Test-Path $Py) {
        & $Py $Daemon --stop --timeout 20
        & $Py $Daemon --cleanup --db $Db
    } else {
        Warn "No .venv: cannot run the cleanup (restrictions end with each process anyway)."
    }
    Step 2 "Removing the logon tasks, the orbit command and its PATH entry"
    Remove-Task $TrayTask
    Remove-Task $DaemonTask
    Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and $_.CommandLine.Contains($Tray) } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Remove-Item $Shim -ErrorAction SilentlyContinue
    if ((Test-Path $BinDir) -and -not (Get-ChildItem $BinDir)) { Remove-Item $BinDir }
    Set-UserPath $BinDir -Remove
    Ok "Orbit removed. Your data is still in $RuntimeDir (delete it to erase history)."
    exit 0
}

Write-Host "`n  Orbit - Installer   ($Root)" -ForegroundColor Cyan

# ── 1. Python environment ─────────────────────────────────────────────────────
Step 1 "Python environment and model"
& (Join-Path $Root "run_local.ps1") setup
if ($LASTEXITCODE -ne 0 -or -not (Test-Path $Pyw)) { Fail "Setup failed; fix the problem above and re-run .\install.ps1" }

# ── 2. Capabilities ───────────────────────────────────────────────────────────
Step 2 "Capabilities"
$env:PYTHONIOENCODING = "utf-8"
& $Py -c @"
from orbit_platform import get_platform
P = get_platform()
d = P.new_desktop()
print('  foreground:', d.capabilities()['foreground'] or 'unavailable', ' idle:', d.capabilities()['idle'] or 'unavailable')
print('  audio:', P.audio.backend(), ' battery:', 'yes' if P.battery.discover() else 'none')
"@

# ── 3. CLI command ────────────────────────────────────────────────────────────
Step 3 "orbit command"
New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
Set-Content -Path $Shim -Encoding ascii -Value @"
@echo off
set PYTHONIOENCODING=utf-8
"$Py" "$Cli" --db "$Db" %*
"@
Set-UserPath $BinDir
Ok "Installed $Shim (on your user PATH; open a new terminal to use 'orbit')."

# ── 4. Logon tasks ────────────────────────────────────────────────────────────
Step 4 "Logon tasks"
New-Item -ItemType Directory -Force -Path $RuntimeDir | Out-Null
$mode = if ($Live) { "--live" } else { "--shadow" }
$daemonArgs = "`"$Daemon`" $mode --db `"$Db`""
$trayArgs = "`"$Tray`" --db `"$Db`""
# Stop a running daemon first (gracefully: it undoes its restrictions), so the new task takes over.
& $Py $Daemon --stop --timeout 20 2>$null | Out-Null
Register-LogonTask $DaemonTask $daemonArgs "Orbit adaptive battery manager (daemon, $mode)" | Out-Null
if (-not $NoTray) { Register-LogonTask $TrayTask $trayArgs "Orbit tray icon" | Out-Null }
else { Remove-Task $TrayTask }

Start-Logon $DaemonTask $daemonArgs
if (-not $NoTray) { Start-Logon $TrayTask $trayArgs }
Ok "Started."

Write-Host "`n  Orbit installed (daemon mode: $(if ($Live) { 'live' } else { 'shadow' }))." -ForegroundColor Green
Write-Host "    orbit status | orbit context | orbit report | orbit history | orbit mode [shadow|live|pause|resume]"
Write-Host "    Log: $RuntimeDir\orbit.log      Remove: .\install.ps1 -Uninstall"
