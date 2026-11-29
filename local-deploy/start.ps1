# safety_layer/local-deploy/start.ps1
# Windows counterpart of start.sh: starts the safety layer as a background
# process, logs to logs\run-<timestamp>\, PID in safety.pid.
#
#   .\start.ps1
#   .\start.ps1 -ListenHost 127.0.0.1 -Port 8080 -ControllerUrl http://127.0.0.1:6060 -Supervisor full

param(
    [string]$ListenHost = "",
    [int]$Port = 0,
    [string]$ControllerUrl = "",
    [ValidateSet("", "off", "life", "full")][string]$Supervisor = "",
    [string]$LogLevel = "",
    [switch]$SkipInstall
)

$ErrorActionPreference = "Continue"
$LocalDeploy = $PSScriptRoot
$Root = Split-Path $LocalDeploy -Parent
$LogsDir = Join-Path $LocalDeploy "logs"
$PidFile = Join-Path $LocalDeploy "safety.pid"
$EnvFile = Join-Path $LocalDeploy ".env"

function Step($m) { Write-Host "[SAFETY] $m" }

if ($env:PYTHON) { $Py = $env:PYTHON }
elseif (Test-Path (Join-Path $Root ".venv\Scripts\python.exe")) { $Py = Join-Path $Root ".venv\Scripts\python.exe" }
else { $Py = "python" }

if (-not $SkipInstall) {
    & $Py -c "import flask, requests" 2>$null
    if ($LASTEXITCODE -ne 0) {
        Step "flask/requests missing; installing from requirements.txt ..."
        & $Py -m pip install -q -r (Join-Path $Root "requirements.txt")
        if ($LASTEXITCODE -ne 0) { throw "pip install failed" }
    } else { Step "Dependencies present (flask, requests)." }
}

& $Py (Join-Path $LocalDeploy "ensure_env.py")
if ($LASTEXITCODE -ne 0) { exit 1 }

foreach ($line in Get-Content $EnvFile) {
    $t = $line.Trim()
    if ($t -and -not $t.StartsWith("#") -and $t.Contains("=")) {
        $k, $v = $t.Split("=", 2)
        $v = $v.Trim().Trim('"').Trim("'")
        if (-not [Environment]::GetEnvironmentVariable($k.Trim(), "Process")) {
            [Environment]::SetEnvironmentVariable($k.Trim(), $v, "Process")
        }
    }
}
if ($ListenHost) { $env:SAFETY_HOST = $ListenHost }
if ($Port) { $env:SAFETY_PORT = "$Port" }
if ($ControllerUrl) { $env:SAFETY_CONTROLLER_URL = $ControllerUrl }
if ($LogLevel) { $env:SAFETY_LOG_LEVEL = $LogLevel }
if ($Supervisor -eq "off") { $env:SAFETY_SUPERVISOR = "0" }
elseif ($Supervisor) { $env:SAFETY_SUPERVISOR = "1"; $env:SAFETY_SUPERVISOR_LEVEL = $Supervisor }
if (-not $env:SAFETY_HOST) { $env:SAFETY_HOST = "0.0.0.0" }
if (-not $env:SAFETY_PORT) { $env:SAFETY_PORT = "8080" }
if (-not $env:SAFETY_CONTROLLER_URL) { $env:SAFETY_CONTROLLER_URL = "http://127.2.0.0:6060" }
if ($env:SAFETY_CONTROLLER_ENV_FILE -and -not [IO.Path]::IsPathRooted($env:SAFETY_CONTROLLER_ENV_FILE)) {
    $env:SAFETY_CONTROLLER_ENV_FILE = [IO.Path]::GetFullPath((Join-Path $LocalDeploy $env:SAFETY_CONTROLLER_ENV_FILE))
}
$env:PYTHONUNBUFFERED = "1"

if (Test-Path $PidFile) {
    $old = Get-Content $PidFile -ErrorAction SilentlyContinue
    if ($old -and (Get-Process -Id $old -ErrorAction SilentlyContinue)) {
        Write-Host "[ERROR] Safety layer already running (PID $old). Run .\stop.ps1 first."; exit 1
    }
}
$ProbeHost = if ($env:SAFETY_HOST -eq "0.0.0.0") { "127.0.0.1" } else { $env:SAFETY_HOST }
try {
    $c = New-Object Net.Sockets.TcpClient; $c.Connect($ProbeHost, [int]$env:SAFETY_PORT); $c.Close()
    Write-Host "[ERROR] Port $($env:SAFETY_PORT) on $ProbeHost is already in use."; exit 1
} catch { }

try { Invoke-RestMethod "$($env:SAFETY_CONTROLLER_URL)/health" -TimeoutSec 3 | Out-Null }
catch { Write-Host "[WARN] Controller not reachable at $($env:SAFETY_CONTROLLER_URL) yet; the layer fails closed until it is." }

$RunName = "run-" + (Get-Date -Format "yyyyMMdd-HHmmss")
$RunDir = Join-Path $LogsDir $RunName
New-Item -ItemType Directory -Force $RunDir | Out-Null
Set-Content -Path (Join-Path $LogsDir ".current-run") -Value $RunName
$env:SAFETY_AUDIT_LOG = Join-Path $RunDir "safety_audit.jsonl"

Step "Starting safety layer on http://$($env:SAFETY_HOST):$($env:SAFETY_PORT) -> $($env:SAFETY_CONTROLLER_URL)"
$proc = Start-Process -FilePath $Py -ArgumentList "-m", "safety_layer" -WorkingDirectory $Root -PassThru -WindowStyle Hidden `
    -RedirectStandardOutput (Join-Path $RunDir "safety.out.log") -RedirectStandardError (Join-Path $RunDir "safety.err.log")
Set-Content -Path $PidFile -Value $proc.Id

for ($i = 0; $i -lt 20; $i++) {
    Start-Sleep 1
    try {
        $h = Invoke-RestMethod "http://$($ProbeHost):$($env:SAFETY_PORT)/health" -TimeoutSec 2
        Write-Host ""
        Step "================ Running ================"
        Step "PID:        $($proc.Id)"
        Step "Listening:  http://$($env:SAFETY_HOST):$($env:SAFETY_PORT)   health: $($h.status)"
        Step "Controller: $($env:SAFETY_CONTROLLER_URL)"
        Step "Audit log:  $($env:SAFETY_AUDIT_LOG)"
        Step "Dashboard:  http://$($ProbeHost):$($env:SAFETY_PORT)/dashboard  (token: SAFETY_AGENT_TOKEN)"
        Step "Agent must use: AGENT_BASE_URL=http://<this-host>:$($env:SAFETY_PORT)  AGENT_TOKEN=<SAFETY_AGENT_TOKEN in $EnvFile>"
        Step "Status: .\status.ps1    Stop: .\stop.ps1"
        exit 0
    } catch { }
    if ($proc.HasExited) {
        Write-Host "[ERROR] Safety layer exited during startup:"
        Get-Content (Join-Path $RunDir "safety.err.log") -Tail 20
        Remove-Item $PidFile -ErrorAction SilentlyContinue
        exit 1
    }
}
Write-Host "[ERROR] Safety layer did not answer /health within 20s. See $RunDir"
exit 1
