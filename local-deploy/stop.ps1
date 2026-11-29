# safety_layer/local-deploy/stop.ps1 -- stop the safety layer by its PID file. Logs are kept.
$PidFile = Join-Path $PSScriptRoot "safety.pid"
if (-not (Test-Path $PidFile)) { Write-Host "[SAFETY] Not running (no safety.pid)."; exit 0 }
$SafetyPid = [int](Get-Content $PidFile)
if (Get-Process -Id $SafetyPid -ErrorAction SilentlyContinue) {
    Stop-Process -Id $SafetyPid -Force
    Write-Host "[SAFETY] Stopped PID $SafetyPid."
} else {
    Write-Host "[SAFETY] PID $SafetyPid was not running."
}
Remove-Item $PidFile -ErrorAction SilentlyContinue
