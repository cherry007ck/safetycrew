# safety_layer/local-deploy/status.ps1 -- process, health, controller, decision counters, log files.
$LocalDeploy = $PSScriptRoot
$PidFile = Join-Path $LocalDeploy "safety.pid"
$EnvFile = Join-Path $LocalDeploy ".env"
$cfg = @{}
if (Test-Path $EnvFile) {
    foreach ($line in Get-Content $EnvFile) {
        $t = $line.Trim()
        if ($t -and -not $t.StartsWith("#") -and $t.Contains("=")) { $k, $v = $t.Split("=", 2); $cfg[$k.Trim()] = $v.Trim() }
    }
}
$SafetyHost = if ($cfg["SAFETY_HOST"] -and $cfg["SAFETY_HOST"] -ne "0.0.0.0") { $cfg["SAFETY_HOST"] } else { "127.0.0.1" }
$Port = if ($cfg["SAFETY_PORT"]) { $cfg["SAFETY_PORT"] } else { "8080" }
$Ctrl = if ($env:SAFETY_CONTROLLER_URL) { $env:SAFETY_CONTROLLER_URL } elseif ($cfg["SAFETY_CONTROLLER_URL"]) { $cfg["SAFETY_CONTROLLER_URL"] } else { "http://127.2.0.0:6060" }

$running = $false
if (Test-Path $PidFile) { $p = [int](Get-Content $PidFile); $running = [bool](Get-Process -Id $p -ErrorAction SilentlyContinue) }
Write-Host ("[SAFETY] Process: " + $(if ($running) { "running (PID $p)" } else { "NOT running" }))
try { $h = Invoke-RestMethod "http://$($SafetyHost):$Port/health" -TimeoutSec 2; Write-Host "[SAFETY] Health: $($h.status), snapshot_age=$($h.snapshot_age)" }
catch { Write-Host "[SAFETY] Health: no answer" }
try { Invoke-RestMethod "$Ctrl/health" -TimeoutSec 2 | Out-Null; Write-Host "[SAFETY] Controller: reachable ($Ctrl)" }
catch { Write-Host "[SAFETY] Controller: NOT reachable ($Ctrl)" }
if ($cfg["SAFETY_AGENT_TOKEN"]) {
    try {
        $s = Invoke-RestMethod "http://$($SafetyHost):$Port/safety/status" -Headers @{ Authorization = "Bearer $($cfg['SAFETY_AGENT_TOKEN'])" } -TimeoutSec 3
        Write-Host "[SAFETY] Decisions: allowed=$($s.counters.allowed) blocked=$($s.counters.blocked)  supervisor=$($s.supervisor.level)"
    } catch { Write-Host "[SAFETY] Decisions: unavailable" }
}
$cur = Join-Path $LocalDeploy "logs\.current-run"
if (Test-Path $cur) {
    $RunDir = Join-Path $LocalDeploy ("logs\" + (Get-Content $cur))
    Write-Host "[SAFETY] Current run logs: $RunDir"
    Get-ChildItem $RunDir | Select-Object Name, Length | Format-Table -AutoSize | Out-String | Write-Host
}
