#requires -Version 5.1
$ErrorActionPreference = "Stop"
$toolsRoot = Split-Path $PSScriptRoot -Parent
$productionRoot = Split-Path $toolsRoot -Parent
$projectRoot = Split-Path $productionRoot -Parent
$patchRoot = Join-Path $toolsRoot "patches"

$targets = @(
    @{ Source = (Join-Path $patchRoot "app\main.py"); Target = (Join-Path $productionRoot "app\main.py"); Relative = "app\main.py" },
    @{ Source = (Join-Path $patchRoot "participant_agent\participant_network_agent.ps1"); Target = (Join-Path $productionRoot "participant_agent\participant_network_agent.ps1"); Relative = "participant_agent\participant_network_agent.ps1" },
    @{ Source = (Join-Path $patchRoot "participant_agent\README.md"); Target = (Join-Path $productionRoot "participant_agent\README.md"); Relative = "participant_agent\README.md" },
    @{ Source = (Join-Path $patchRoot "web\App.tsx"); Target = (Join-Path $productionRoot "web\src\App.tsx"); Relative = "web\src\App.tsx" },
    @{ Source = (Join-Path $patchRoot "web\participant-network-agent.zip"); Target = (Join-Path $productionRoot "web\public\participant-agent\participant-network-agent.zip"); Relative = "web\public\participant-agent\participant-network-agent.zip" },
    @{ Source = (Join-Path $patchRoot "web\package-lock.json"); Target = (Join-Path $productionRoot "web\package-lock.json"); Relative = "web\package-lock.json" },
    @{ Source = (Join-Path $patchRoot "production.gitignore"); Target = (Join-Path $productionRoot ".gitignore"); Relative = ".gitignore" }
)
foreach ($item in $targets) {
    if (-not (Test-Path -LiteralPath $item.Source)) { throw "Patch source missing: $($item.Source)" }
    if (-not (Test-Path -LiteralPath $item.Target)) { throw "Project target missing: $($item.Target)" }
}

$backupRoot = Join-Path $productionRoot ("backups\session-manager-patch-" + (Get-Date -Format "yyyyMMdd-HHmmss"))
New-Item -ItemType Directory -Force -Path $backupRoot | Out-Null
foreach ($item in $targets) {
    $backupPath = Join-Path $backupRoot $item.Relative
    New-Item -ItemType Directory -Force -Path (Split-Path $backupPath -Parent) | Out-Null
    Copy-Item -LiteralPath $item.Target -Destination $backupPath -Force
}

try {
    foreach ($item in $targets) {
        Copy-Item -LiteralPath $item.Source -Destination $item.Target -Force
    }
    $python = Get-Command python.exe -ErrorAction SilentlyContinue
    if (-not $python) {
        $fallback = Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\python.exe"
        if (-not (Test-Path $fallback)) { throw "python.exe was not found for syntax validation." }
        $pythonPath = $fallback
    } else { $pythonPath = $python.Source }

    & $pythonPath -m py_compile (Join-Path $productionRoot "app\main.py")
    if ($LASTEXITCODE -ne 0) { throw "Backend Python syntax validation failed." }
    & $pythonPath -m py_compile (Join-Path $toolsRoot "windows-controller\windows_agent.py")
    if ($LASTEXITCODE -ne 0) { throw "Windows controller Python syntax validation failed." }

    $docker = Get-Command docker.exe -ErrorAction SilentlyContinue
    if (-not $docker) { throw "Docker Desktop CLI is required to activate the backend and web changes." }
    Push-Location $productionRoot
    try {
        & $docker.Source compose -p llm-qoe-hp --env-file ".env.production" -f "docker-compose.yml" up -d --build api web
        if ($LASTEXITCODE -ne 0) { throw "Docker Compose could not rebuild the llm-qoe-hp API and web services." }
    } finally {
        Pop-Location
    }
    $healthy = $false
    for ($i = 0; $i -lt 60; $i++) {
        Start-Sleep -Seconds 2
        try {
            $null = Invoke-RestMethod -Uri "http://127.0.0.1:8088/health/ready" -TimeoutSec 3
            $healthy = $true
            break
        } catch {}
    }
    if (-not $healthy) { throw "The rebuilt API did not become healthy at http://127.0.0.1:8088/health/ready." }

    $patchPayloadBackup = Join-Path $backupRoot "patch-payload"
    Move-Item -LiteralPath $patchRoot -Destination $patchPayloadBackup -Force

    Write-Host "Session-manager patch installed, Python syntax checks passed, and API/web containers rebuilt."
    Write-Host "Backup: $backupRoot"
    Write-Host "No existing files were deleted. Patch payload and original files are backed up. controller.env remains in ProgramData."
} catch {
    Write-Warning "Patch installation failed. Restoring the original files."
    foreach ($item in $targets) {
        $backupPath = Join-Path $backupRoot $item.Relative
        if (Test-Path -LiteralPath $backupPath) {
            Copy-Item -LiteralPath $backupPath -Destination $item.Target -Force
        }
    }
    try {
        $docker = Get-Command docker.exe -ErrorAction SilentlyContinue
        if ($docker) {
            Push-Location $productionRoot
            try {
                & $docker.Source compose -p llm-qoe-hp --env-file ".env.production" -f "docker-compose.yml" up -d --build api web | Out-Null
            } finally { Pop-Location }
        }
    } catch {
        Write-Warning "Source files were restored, but Docker rollback rebuild also failed. Inspect the API container before continuing."
    }
    throw
}
