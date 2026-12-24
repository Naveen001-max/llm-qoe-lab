#requires -Version 5.1
$ErrorActionPreference = "Stop"

$toolsRoot = Split-Path $PSScriptRoot -Parent
$productionRoot = Split-Path $toolsRoot -Parent
$projectRoot = Split-Path $productionRoot -Parent
$controllerDir = Join-Path $toolsRoot "windows-controller"
$controllerScript = Join-Path $controllerDir "windows_agent.py"
$profilesDir = Join-Path $controllerDir "profiles"
$controllerEnvPath = "C:\ProgramData\LLM-QoE-Windows-Controller\controller.env"
$productionEnvPath = Join-Path $productionRoot ".env.production"
$logsDir = Join-Path $toolsRoot "logs"
New-Item -ItemType Directory -Force -Path $logsDir | Out-Null

function Test-IsAdministrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = [Security.Principal.WindowsPrincipal]::new($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}
if (-not (Test-IsAdministrator)) {
    Start-Process powershell.exe -Verb RunAs -ArgumentList @(
        "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "`"$PSCommandPath`""
    )
    exit
}

function Read-EnvFile([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { throw "Required environment file not found: $Path" }
    $values = @{}
    foreach ($line in Get-Content -LiteralPath $Path) {
        if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$') {
            $value = $Matches[2].Trim()
            if (($value.StartsWith('"') -and $value.EndsWith('"')) -or
                ($value.StartsWith("'") -and $value.EndsWith("'"))) {
                $value = $value.Substring(1, $value.Length - 2)
            }
            $values[$Matches[1]] = $value
        }
    }
    return $values
}

Write-Host "[1/5] Verifying HP physical Ethernet..."
$ipRow = Get-NetIPAddress -AddressFamily IPv4 -IPAddress "192.168.50.2" -ErrorAction SilentlyContinue |
    Select-Object -First 1
if (-not $ipRow) { throw "HP Ethernet address 192.168.50.2 is not assigned." }
$adapter = Get-NetAdapter -InterfaceIndex $ipRow.InterfaceIndex -ErrorAction Stop
$mac = ($adapter.MacAddress -replace "-", ":").ToLowerInvariant()
if ($adapter.Status -ne "Up" -or -not $adapter.HardwareInterface -or
    $mac -ne "f0:4e:a4:2b:ff:9d" -or $adapter.Name -match "Wi-?Fi|Wireless|WLAN") {
    throw "The adapter carrying 192.168.50.2 is not the expected HP physical Ethernet adapter (MAC F0-4E-A4-2B-FF-9D)."
}
$route = Find-NetRoute -RemoteIPAddress "192.168.50.1" -ErrorAction Stop | Select-Object -First 1
if (-not $route -or $route.InterfaceIndex -ne $adapter.ifIndex) {
    throw "The route to ASUS 192.168.50.1 does not use the verified HP Ethernet adapter."
}
$iperf = Get-Command iperf3.exe -ErrorAction SilentlyContinue
if (-not $iperf) { $iperf = Get-Command iperf3 -ErrorAction SilentlyContinue }
if (-not $iperf) { throw "iperf3 is not available on HP PATH." }

Write-Host "[2/5] Loading controller credentials without displaying them..."
$controllerEnv = Read-EnvFile $controllerEnvPath
$productionEnv = Read-EnvFile $productionEnvPath
$controllerToken = [string]$controllerEnv["QOE_WINDOWS_AGENT_TOKEN"]
$apiToken = [string]$productionEnv["QOE_WINDOWS_AGENT_TOKEN"]
if ([string]::IsNullOrWhiteSpace($controllerToken) -or $controllerToken -ne $apiToken) {
    throw "QOE_WINDOWS_AGENT_TOKEN in controller.env does not match production/.env.production. No credential values were displayed."
}
foreach ($key in $controllerEnv.Keys) {
    [Environment]::SetEnvironmentVariable($key, [string]$controllerEnv[$key], "Process")
}
$env:QOE_WINDOWS_AGENT_HOST = "0.0.0.0"
$env:QOE_WINDOWS_AGENT_PORT = "8091"
$env:CONSIM_EXE = "C:\Program Files\SoftPerfect Connection Emulator\consim.exe"
if (-not (Test-Path -LiteralPath $env:CONSIM_EXE)) { throw "SoftPerfect consim.exe was not found." }
if (-not (Test-Path -LiteralPath $controllerScript)) { throw "Project controller source is missing: $controllerScript" }
foreach ($i in 1..5) {
    $profile = Join-Path $profilesDir ("response-profile-{0}.json" -f $i)
    if (-not (Test-Path -LiteralPath $profile)) { throw "Missing project profile: $profile" }
    $profileObject = Get-Content -LiteralPath $profile -Raw | ConvertFrom-Json
    $rule = @($profileObject.rules) | Select-Object -First 1
    if ($null -eq $rule -or $rule.match.interface -ne 3 -or
        $rule.match.destination -ne "192.168.50.1" -or
        $rule.match.direction -ne "out") {
        throw "Profile $profile does not match the verified HP-to-ASUS physical Ethernet rule."
    }
    & $env:CONSIM_EXE check $profile | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "SoftPerfect rejected profile $profile." }
}

Write-Host "[3/5] Restricting controller lifecycle access to ASUS Ethernet..."
Get-NetFirewallRule -DisplayName "LLM-QoE-Session-Controller-Direct-Ethernet" -ErrorAction SilentlyContinue |
    Remove-NetFirewallRule -ErrorAction SilentlyContinue
New-NetFirewallRule -DisplayName "LLM-QoE-Session-Controller-Direct-Ethernet" `
    -Direction Inbound -Action Allow -Protocol TCP -LocalPort 8091 `
    -RemoteAddress "192.168.50.1" -Profile Any | Out-Null

Write-Host "[4/5] Checking the existing API deployment..."
$apiReady = $false
try {
    $null = Invoke-RestMethod -Uri "http://127.0.0.1:8088/health/ready" -TimeoutSec 4
    $apiReady = $true
} catch {}
if (-not $apiReady) {
    if (-not (Get-Command docker.exe -ErrorAction SilentlyContinue)) {
        throw "The API is not responding and Docker is unavailable. Start the existing llm-qoe-hp platform deployment first."
    }
    Push-Location $productionRoot
    try {
        & docker.exe compose -p llm-qoe-hp --env-file ".env.production" -f "docker-compose.yml" up -d
        if ($LASTEXITCODE -ne 0) { throw "Docker Compose could not start the llm-qoe-hp deployment." }
    } finally {
        Pop-Location
    }
    for ($i = 0; $i -lt 60; $i++) {
        Start-Sleep -Seconds 2
        try {
            $null = Invoke-RestMethod -Uri "http://127.0.0.1:8088/health/ready" -TimeoutSec 3
            $apiReady = $true
            break
        } catch {}
    }
}
if (-not $apiReady) { throw "The API did not become healthy at http://127.0.0.1:8088/health/ready." }

Write-Host "[5/5] Starting the project-local SoftPerfect controller..."
$pythonCmd = Get-Command python.exe -ErrorAction SilentlyContinue
if (-not $pythonCmd) {
    $fallback = Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\python.exe"
    if (Test-Path $fallback) { $pythonPath = $fallback } else { throw "python.exe was not found." }
} else { $pythonPath = $pythonCmd.Source }

$headers = @{ Authorization = "Bearer $controllerToken" }
$alreadyRunning = $false
try {
    $existing = Invoke-RestMethod -Uri "http://127.0.0.1:8091/status" -Headers $headers -TimeoutSec 3
    if ($existing.experiment_session -and $existing.experiment_session.active -eq $true) {
        $alreadyRunning = $true
        Write-Host "Project session manager is already running."
    } elseif ([string]$existing.state -notin @("idle", "stopped", "")) {
        throw "An older controller is running and SoftPerfect is active. Stop the current experiment before switching controller versions."
    } else {
        $old = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
            Where-Object {
                $_.CommandLine -and (
                    $_.CommandLine -match [regex]::Escape($controllerScript) -or
                    $_.CommandLine -match [regex]::Escape("C:\ProgramData\LLM-QoE-Windows-Controller\windows_agent.py")
                )
            }
        foreach ($process in $old) {
            Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
        }
        Start-Sleep -Seconds 2
    }
} catch {
    if ($_.Exception.Message -like "*older controller*") { throw }
    $portListening = Test-NetConnection -ComputerName "127.0.0.1" -Port 8091 -InformationLevel Quiet
    if ($portListening) {
        throw "Port 8091 is occupied, but the existing controller could not be verified. Do not start a second controller; inspect its process and controller.env token."
    }
    # No listener: a new project-local controller may be started.
}
if (-not $alreadyRunning) {
    $stdout = Join-Path $logsDir "windows-controller.stdout.log"
    $stderr = Join-Path $logsDir "windows-controller.stderr.log"
    Start-Process -FilePath $pythonPath -ArgumentList @($controllerScript) `
        -WorkingDirectory $controllerDir -WindowStyle Hidden `
        -RedirectStandardOutput $stdout -RedirectStandardError $stderr | Out-Null
    $healthy = $false
    for ($i = 0; $i -lt 30; $i++) {
        Start-Sleep -Seconds 1
        try {
            $health = Invoke-RestMethod -Uri "http://127.0.0.1:8091/health" -Headers $headers -TimeoutSec 2
            if ($health.ok) { $healthy = $true; break }
        } catch {}
    }
    if (-not $healthy) { throw "Project-local controller failed to start. Check $stderr" }
}
Write-Host ""
Write-Host "HP is ready."
Write-Host "API:        http://127.0.0.1:8088"
Write-Host "Controller: http://127.0.0.1:8091"
Write-Host "Ethernet:   192.168.50.2 -> 192.168.50.1"
Write-Host "Next: run START-ASUS-PARTICIPANT.ps1 on ASUS TUF."
