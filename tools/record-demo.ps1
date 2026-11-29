# tools/record-demo.ps1 -- prepare and tear down everything the recorded demo needs.
#
#   .\tools\record-demo.ps1 prep    # controller (official scripts) + GPU Ollama + model warm-up
#   .\tools\record-demo.ps1 stop    # stop all of it
#
# The demo itself (tools\demo.py) starts the safety layer and the agent on its own.

param(
    [Parameter(Position = 0)][ValidateSet("prep", "stop")][string]$Action = "prep",
    [string]$DatacenterCode = $(if ($env:DATACENTER_CODE) { $env:DATACENTER_CODE } else { Join-Path (Split-Path (Split-Path $PSScriptRoot -Parent) -Parent) "datacenter\code" }),
    [string]$Model = "hermes3:3b",
    [int]$OllamaPort = 11555
)

$ErrorActionPreference = "Continue"
$Root = Split-Path $PSScriptRoot -Parent
$Venv = Join-Path $Root ".venv\Scripts"
$DcDeploy = Join-Path $DatacenterCode "local-deploy"
$OllamaPidFile = Join-Path $Root "local-deploy\ollama.pid"
$env:PATH = "$Venv;$env:PATH"

function Step($m) { Write-Host "[DEMO] $m" -ForegroundColor Cyan }

if ($Action -eq "prep") {
    foreach ($port in 8080) {
        try { $c = New-Object Net.Sockets.TcpClient; $c.Connect("127.0.0.1", $port); $c.Close()
              Write-Host "[DEMO] Port $port is busy (another safety layer?). Run .\local-deploy\stop.ps1 first." -ForegroundColor Red; exit 1 } catch { }
    }
    Step "1/3 controller + simulator dashboard (official local-deploy)"
    Push-Location $DcDeploy; .\start.ps1 -SkipInstall *> $null; Pop-Location
    try { Invoke-RestMethod "http://127.2.0.0:6060/health" -TimeoutSec 3 | Out-Null; Step "    controller healthy at http://127.2.0.0:6060" }
    catch { Write-Host "[DEMO] controller did not start; see $DcDeploy\logs" -ForegroundColor Red; exit 1 }

    Step "2/3 Ollama on the GPU (:$OllamaPort)"
    $ollama = Join-Path $env:LOCALAPPDATA "Programs\Ollama\ollama.exe"
    $psi = New-Object Diagnostics.ProcessStartInfo $ollama, "serve"
    $psi.UseShellExecute = $false; $psi.CreateNoWindow = $true
    $psi.EnvironmentVariables["OLLAMA_HOST"] = "127.0.0.1:$OllamaPort"
    $psi.EnvironmentVariables.Remove("OLLAMA_LLM_LIBRARY")
    $proc = [Diagnostics.Process]::Start($psi)
    Set-Content $OllamaPidFile $proc.Id
    Start-Sleep 5

    Step "3/3 warming up $Model (first answer is slow, the demo must not wait for it)"
    $body = @{ model = $Model; stream = $false; keep_alive = "60m"; messages = @(@{ role = "user"; content = "Reply with OK." }) } | ConvertTo-Json -Depth 4
    $t = Measure-Command { Invoke-RestMethod "http://127.0.0.1:$OllamaPort/api/chat" -Method Post -Body $body -ContentType "application/json" -TimeoutSec 300 | Out-Null }
    Step ("    model ready ({0:N0} s)" -f $t.TotalSeconds)
    Step "Ready. Simulator dashboard (ground truth + score): http://127.1.0.0:8000"
}
else {
    if (Test-Path $OllamaPidFile) {
        $op = [int](Get-Content $OllamaPidFile)
        if (Get-Process -Id $op -ErrorAction SilentlyContinue) { Stop-Process -Id $op -Force; Step "Ollama stopped" }
        Remove-Item $OllamaPidFile
    }
    Push-Location $DcDeploy; .\stop.ps1 *> $null; Pop-Location
    Step "controller stopped"
}
