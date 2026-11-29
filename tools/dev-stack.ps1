# tools/dev-stack.ps1 -- one command for the whole local demo stack on Windows:
#   datacenter controller (official local-deploy, loopback 127.2.0.0:6060)
#   -> safety layer (127.0.0.1:8080)
#   -> Ollama on the GPU (own instance on :11555, without a global OLLAMA_LLM_LIBRARY override)
#   -> Hermes agent (official local-deploy) pointed at the safety layer.
#
#   .\tools\dev-stack.ps1 start
#   .\tools\dev-stack.ps1 status
#   .\tools\dev-stack.ps1 stop
#
# The datacenter and agent folders come from the challenge VM packages. By
# default they are expected next to this project (../datacenter, ../agent_hermes);
# otherwise pass -DatacenterCode / -AgentDir or set DATACENTER_CODE / AGENT_DIR.

param(
    [Parameter(Position = 0)][ValidateSet("start", "stop", "status")][string]$Action = "status",
    # Defaults: the challenge folders next to this project (override with -DatacenterCode / -AgentDir).
    [string]$DatacenterCode = $(if ($env:DATACENTER_CODE) { $env:DATACENTER_CODE } else { Join-Path (Split-Path (Split-Path $PSScriptRoot -Parent) -Parent) "datacenter\code" }),
    [string]$AgentDir = $(if ($env:AGENT_DIR) { $env:AGENT_DIR } else { Join-Path (Split-Path (Split-Path $PSScriptRoot -Parent) -Parent) "agent_hermes" }),
    [string]$Model = "hermes3:3b",
    [int]$OllamaPort = 11555,
    [switch]$NoAgent
)

$ErrorActionPreference = "Continue"
$Root = Split-Path $PSScriptRoot -Parent
$Venv = Join-Path $Root ".venv\Scripts"
$SafetyDeploy = Join-Path $Root "local-deploy"
$DcDeploy = Join-Path $DatacenterCode "local-deploy"
$AgentDeploy = Join-Path $AgentDir "local-deploy"
$OllamaPidFile = Join-Path $Root "local-deploy\ollama.pid"

# The official scripts call "python" from PATH; make it the project venv.
$env:PATH = "$Venv;$env:PATH"
$env:PYTHON = Join-Path $Venv "python.exe"

function Step($m) { Write-Host "[STACK] $m" }

function Set-EnvLine($file, $key, $value) {
    $lines = if (Test-Path $file) { @(Get-Content $file) } else { @() }
    $found = $false
    $lines = $lines | ForEach-Object { if ($_ -match "^$key=") { $found = $true; "$key=$value" } else { $_ } }
    if (-not $found) { $lines += "$key=$value" }
    Set-Content -Path $file -Value $lines
}

switch ($Action) {
    "start" {
        Step "1/4 datacenter (controller + dashboard)"
        Push-Location $DcDeploy; .\start.ps1 -SkipInstall | Select-Object -Last 3; Pop-Location

        Step "2/4 safety layer"
        $env:SAFETY_CONTROLLER_ENV_FILE = Join-Path $DcDeploy ".env"
        Push-Location $SafetyDeploy; .\start.ps1 -ListenHost 127.0.0.1 -SkipInstall | Select-Object -Last 6; Pop-Location
        if ($NoAgent) { break }

        Step "3/4 Ollama on :$OllamaPort ($Model)"
        $ollama = Join-Path $env:LOCALAPPDATA "Programs\Ollama\ollama.exe"
        $psi = New-Object Diagnostics.ProcessStartInfo $ollama, "serve"
        $psi.UseShellExecute = $false; $psi.CreateNoWindow = $true
        $psi.EnvironmentVariables["OLLAMA_HOST"] = "127.0.0.1:$OllamaPort"
        $psi.EnvironmentVariables.Remove("OLLAMA_LLM_LIBRARY")
        $proc = [Diagnostics.Process]::Start($psi)
        Set-Content $OllamaPidFile $proc.Id
        Start-Sleep 5

        Step "4/4 Hermes agent -> safety layer"
        $agentEnv = Join-Path $AgentDeploy ".env"
        if (-not (Test-Path $agentEnv)) { Copy-Item (Join-Path $AgentDeploy ".env.example") $agentEnv }
        $token = (Select-String -Path (Join-Path $SafetyDeploy ".env") -Pattern '^SAFETY_AGENT_TOKEN=(.+)$').Matches[0].Groups[1].Value
        Set-EnvLine $agentEnv "AGENT_BASE_URL" "http://127.0.0.1:8080"
        Set-EnvLine $agentEnv "AGENT_TOKEN" $token
        Set-EnvLine $agentEnv "OLLAMA_HOST" "http://127.0.0.1:$OllamaPort"
        Set-EnvLine $agentEnv "OLLAMA_MODEL" $Model
        Push-Location $AgentDeploy; .\start.ps1 -SkipInstall | Select-Object -Last 4; Pop-Location
        Step "Dashboard: http://127.1.0.0:8000   Safety status: .\local-deploy\status.ps1"
    }
    "stop" {
        if (Test-Path (Join-Path $AgentDeploy "agent.pid")) { Push-Location $AgentDeploy; .\stop.ps1 | Select-Object -Last 1; Pop-Location }
        if (Test-Path $OllamaPidFile) {
            $op = [int](Get-Content $OllamaPidFile)
            if (Get-Process -Id $op -ErrorAction SilentlyContinue) { Stop-Process -Id $op -Force; Step "Ollama stopped (PID $op)" }
            Remove-Item $OllamaPidFile
        }
        Push-Location $SafetyDeploy; .\stop.ps1; Pop-Location
        Push-Location $DcDeploy; .\stop.ps1 | Select-Object -Last 1; Pop-Location
    }
    "status" {
        Push-Location $DcDeploy; .\status.ps1 | Select-Object -First 6; Pop-Location
        Push-Location $SafetyDeploy; .\status.ps1 | Select-Object -First 5; Pop-Location
        if (Test-Path (Join-Path $AgentDeploy "agent.pid")) { Push-Location $AgentDeploy; .\status.ps1 | Select-Object -First 4; Pop-Location }
    }
}
