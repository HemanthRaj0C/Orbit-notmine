<#
.SYNOPSIS
  Orbit - local developer runner for Windows (the core commands of run_local.sh).

.DESCRIPTION
  .\run_local.ps1 setup            create .venv and install requirements (+ dev requirements)
  .\run_local.ps1 start            start the daemon (shadow by default) and the tray in the background
  .\run_local.ps1 start -Live      start the daemon defaulting to live mode (enforcement still needs
                                   enforcer.windows.enabled: true in config.yaml)
  .\run_local.ps1 stop             stop gracefully (named stop event), then undo leftovers (--cleanup)
  .\run_local.ps1 restart          stop + start
  .\run_local.ps1 restart-daemon   restart only the daemon (used by the tray; restarts the
                                   "Orbit" logon task instead when install.ps1 registered it)
  .\run_local.ps1 status           orbit status          .\run_local.ps1 context   orbit context
  .\run_local.ps1 report           orbit report          .\run_local.ps1 history   orbit history
  .\run_local.ps1 cleanup          undo restrictions a crashed daemon left behind
  .\run_local.ps1 test [args]      pytest -m "not systemd_user" [args], at below-normal priority

  Runtime data (database, log, PID file, state.json) lives in %LOCALAPPDATA%\Orbit
  (or $env:ORBIT_RUNTIME_DIR). The local database is sandbox.db; install.ps1 uses orbit.db.
  Never needs administrator rights.
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)] [string] $Command = "help",
    [switch] $Live,
    [Parameter(Position = 1, ValueFromRemainingArguments = $true)] [string[]] $Rest = @()
)

# Native tools report through $LASTEXITCODE; "Stop" would turn their stderr into errors (PS 5.1).
$ErrorActionPreference = "Continue"
$Root = $PSScriptRoot
$Venv = Join-Path $Root ".venv"
$Py = Join-Path $Venv "Scripts\python.exe"
$Pyw = Join-Path $Venv "Scripts\pythonw.exe"
$RuntimeDir = if ($env:ORBIT_RUNTIME_DIR) { $env:ORBIT_RUNTIME_DIR } else { Join-Path $env:LOCALAPPDATA "Orbit" }
$Db = Join-Path $RuntimeDir "sandbox.db"
$DaemonPid = Join-Path $RuntimeDir "daemon.pid"
$TrayPid = Join-Path $RuntimeDir "tray.pid"
$Daemon = Join-Path $Root "tools\orbit_daemon.py"
$Cli = Join-Path $Root "cli\__init__.py"
$Tray = Join-Path $Root "cli\tray.py"
$TaskName = "Orbit"

function Info($m) { Write-Host "  > $m" -ForegroundColor Cyan }
function Ok($m)   { Write-Host "  + $m" -ForegroundColor Green }
function Warn($m) { Write-Host "  ! $m" -ForegroundColor Yellow }
function Fail($m) { Write-Host "  x $m" -ForegroundColor Red; exit 1 }

function Find-BasePython {
    foreach ($c in @(@("py", "-3"), @("python"), @("python3"))) {
        $exe = Get-Command $c[0] -ErrorAction SilentlyContinue
        if (-not $exe) { continue }
        $pyArgs = @($c | Select-Object -Skip 1)
        $ver = & $exe.Source @pyArgs -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
        if ($LASTEXITCODE -eq 0 -and $ver -and ([version]$ver -ge [version]"3.10")) {
            return , ([string[]](@($exe.Source) + $pyArgs))
        }
    }
    return $null
}

function Initialize-Env([switch] $Dev) {
    if (-not (Test-Path $Py)) {
        $base = Find-BasePython
        if (-not $base) { Fail "Python 3.10+ not found (install it from python.org or the Microsoft Store)." }
        Info "Creating $Venv ..."
        $baseArgs = @($base | Select-Object -Skip 1)
        & $base[0] @baseArgs -m venv $Venv
        if ($LASTEXITCODE -ne 0) { Fail "python -m venv failed." }
    }
    $req = Join-Path $Root "requirements.txt"
    $stamp = Join-Path $Venv ".orbit-requirements"
    $want = (Get-FileHash $req).Hash
    if ($Dev) { $want += (Get-FileHash (Join-Path $Root "requirements-dev.txt")).Hash }
    if (-not (Test-Path $stamp) -or (Get-Content $stamp -Raw).Trim() -ne $want) {
        Info "Installing Python packages ..."
        & $Py -m pip install -q --disable-pip-version-check -r $req
        if ($LASTEXITCODE -ne 0) { Fail "pip install -r requirements.txt failed." }
        if ($Dev) {
            & $Py -m pip install -q --disable-pip-version-check -r (Join-Path $Root "requirements-dev.txt")
            if ($LASTEXITCODE -ne 0) { Fail "pip install -r requirements-dev.txt failed." }
        }
        Set-Content -Path $stamp -Value $want -Encoding ascii
        Ok "Python environment ready."
    }
    if (-not (Test-Path (Join-Path $Root "model\artifacts\base_model.joblib"))) {
        Info "Training the base model (first run) ..."
        & $Py (Join-Path $Root "scripts\train_base_model.py")
        if ($LASTEXITCODE -ne 0) { Fail "Model training failed." }
    }
}

function Get-LivePid([string] $file, [string] $marker) {
    if (-not (Test-Path $file)) { return $null }
    $procId = 0
    if (-not [int]::TryParse((Get-Content $file -Raw).Trim(), [ref] $procId)) { return $null }
    $p = Get-CimInstance Win32_Process -Filter "ProcessId=$procId" -ErrorAction SilentlyContinue
    if ($p -and $p.CommandLine -and $p.CommandLine.Contains($marker)) { return $procId }
    return $null
}

function Test-TaskInstalled {
    & schtasks.exe /Query /TN $TaskName 2>$null | Out-Null
    return ($LASTEXITCODE -eq 0)
}

function Start-Daemon {
    if (Get-LivePid $DaemonPid "orbit_daemon.py") { Warn "The Orbit daemon is already running."; return }
    New-Item -ItemType Directory -Force -Path $RuntimeDir | Out-Null
    $modeArg = if ($Live) { "--live" } else { "--shadow" }
    Info "Starting the Orbit daemon ($modeArg, database $Db) ..."
    $p = Start-Process -FilePath $Pyw -ArgumentList @("`"$Daemon`"", $modeArg, "--db", "`"$Db`"") `
        -WorkingDirectory $Root -PassThru -WindowStyle Hidden
    try { $p.PriorityClass = "BelowNormal" } catch { }
    for ($i = 0; $i -lt 200 -and -not (Get-LivePid $DaemonPid "orbit_daemon.py"); $i++) { Start-Sleep -Milliseconds 200 }
    if (Get-LivePid $DaemonPid "orbit_daemon.py") { Ok "Daemon running (log: $RuntimeDir\orbit.log)." }
    else { Warn "The daemon did not start; see $RuntimeDir\orbit.log" }
}

function Start-Tray {
    if (Get-LivePid $TrayPid "tray.py") { Warn "The Orbit tray is already running."; return }
    & $Py -c "import pystray, PIL" 2>$null
    if ($LASTEXITCODE -ne 0) { Warn "The tray needs pystray + Pillow (.\run_local.ps1 setup)."; return }
    $p = Start-Process -FilePath $Pyw -ArgumentList @("`"$Tray`"", "--db", "`"$Db`"") `
        -WorkingDirectory $Root -PassThru -WindowStyle Hidden
    Set-Content -Path $TrayPid -Value $p.Id -Encoding ascii
    Ok "Tray started."
}

function Stop-Daemon {
    $procId = Get-LivePid $DaemonPid "orbit_daemon.py"
    if (-not $procId) { Info "The daemon was not running." }
    else {
        Info "Stopping the daemon (PID $procId) gracefully ..."
        & $Py $Daemon --stop --timeout 20
        if (Get-LivePid $DaemonPid "orbit_daemon.py") {
            Warn "It did not stop in time; ending it (its restrictions are undone below)."
            Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue
        }
    }
    & $Py $Daemon --cleanup --db $Db
}

function Stop-Tray {
    $procId = Get-LivePid $TrayPid "tray.py"
    if ($procId) { Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue; Ok "Tray stopped." }
    Remove-Item $TrayPid -ErrorAction SilentlyContinue
}

function Restart-Daemon {
    if (Test-TaskInstalled) {
        $installedDb = Join-Path $RuntimeDir "orbit.db"
        & $Py $Daemon --stop --timeout 20 | Out-Null
        & $Py $Daemon --cleanup --db $installedDb | Out-Null
        & schtasks.exe /Run /TN $TaskName | Out-Null
        if ($LASTEXITCODE -ne 0) { Fail "schtasks /Run /TN $TaskName failed." }
        Ok "Logon task '$TaskName' restarted."
    } else {
        Stop-Daemon
        Start-Daemon
    }
}

function Invoke-Cli([string[]] $cliArgs) {
    $env:PYTHONIOENCODING = "utf-8"
    & $Py $Cli --db $Db @cliArgs
    exit $LASTEXITCODE
}

switch ($Command.ToLower()) {
    "setup"          { Initialize-Env -Dev; Ok "Setup complete." }
    "start"          { Initialize-Env; Start-Daemon; Start-Tray }
    "stop"           { if (Test-Path $Py) { Stop-Tray; Stop-Daemon } }
    "restart"        { Initialize-Env; Stop-Tray; Stop-Daemon; Start-Daemon; Start-Tray }
    "restart-daemon" { Initialize-Env; Restart-Daemon }
    "restart-tray"   { Initialize-Env; Stop-Tray; Start-Tray }
    "cleanup"        { Initialize-Env; & $Py $Daemon --cleanup --db $Db; exit $LASTEXITCODE }
    "status"         { Initialize-Env; Invoke-Cli (@("status") + $Rest) }
    "context"        { Initialize-Env; Invoke-Cli (@("context") + $Rest) }
    "report"         { Initialize-Env; Invoke-Cli (@("report") + $Rest) }
    "history"        { Initialize-Env; Invoke-Cli (@("history") + $Rest) }
    "test" {
        Initialize-Env -Dev
        Info "Running the test suite (pytest -m `"not systemd_user`") at below-normal priority ..."
        $argLine = (@("-m", "pytest", "-m", "`"not systemd_user`"") + $Rest) -join " "
        $p = Start-Process -FilePath $Py -ArgumentList $argLine -WorkingDirectory $Root -NoNewWindow -PassThru
        try { $p.PriorityClass = "BelowNormal" } catch { }
        $p.WaitForExit()
        if ($p.ExitCode -eq 0) { Ok "All tests passed." } else { Warn "pytest exited with $($p.ExitCode)." }
        exit $p.ExitCode
    }
    default { Get-Help $PSCommandPath -Detailed | Out-String | Write-Host }
}
