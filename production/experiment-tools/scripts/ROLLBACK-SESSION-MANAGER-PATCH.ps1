#requires -Version 5.1
$ErrorActionPreference = "Stop"
$toolsRoot = Split-Path $PSScriptRoot -Parent
$productionRoot = Split-Path $toolsRoot -Parent
$backupParent = Join-Path $productionRoot "backups"
$backup = Get-ChildItem -Path $backupParent -Directory -Filter "session-manager-patch-*" -ErrorAction SilentlyContinue |
    Sort-Object LastWriteTime -Descending | Select-Object -First 1
if (-not $backup) { throw "No session-manager patch backup was found." }

try {
    & (Join-Path $PSScriptRoot "STOP-EXPERIMENT.ps1")
} catch {
    Write-Warning "Could not confirm a clean controller stop before rollback: $($_.Exception.Message)"
}
$controllerScriptPath = Join-Path $toolsRoot "windows-controller\windows_agent.py"
Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
    Where-Object {
        $_.CommandLine -and (
            $_.CommandLine -match [regex]::Escape($controllerScriptPath) -or
            $_.CommandLine -match [regex]::Escape("C:\ProgramData\LLM-QoE-Windows-Controller\windows_agent.py")
        )
    } | ForEach-Object {
        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
    }

$restore = @(
    @{ Relative = "app\main.py"; Target = (Join-Path $productionRoot "app\main.py") },
    @{ Relative = "participant_agent\participant_network_agent.ps1"; Target = (Join-Path $productionRoot "participant_agent\participant_network_agent.ps1") },
    @{ Relative = "participant_agent\README.md"; Target = (Join-Path $productionRoot "participant_agent\README.md") },
    @{ Relative = "web\src\App.tsx"; Target = (Join-Path $productionRoot "web\src\App.tsx") },
    @{ Relative = "web\public\participant-agent\participant-network-agent.zip"; Target = (Join-Path $productionRoot "web\public\participant-agent\participant-network-agent.zip") },
    @{ Relative = "web\package-lock.json"; Target = (Join-Path $productionRoot "web\package-lock.json") },
    @{ Relative = ".gitignore"; Target = (Join-Path $productionRoot ".gitignore") }
)
foreach ($item in $restore) {
    $source = Join-Path $backup.FullName $item.Relative
    if (Test-Path -LiteralPath $source) {
        Copy-Item -LiteralPath $source -Destination $item.Target -Force
    }
}

# Restore the pre-session-manager controller source from its untouched ProgramData installation.
$programDataController = "C:\ProgramData\LLM-QoE-Windows-Controller\windows_agent.py"
$projectController = Join-Path $toolsRoot "windows-controller\windows_agent.py"
$programDataProfiles = "C:\ProgramData\LLM-QoE-Windows-Controller\profiles"
$projectProfiles = Join-Path $toolsRoot "windows-controller\profiles"
if (Test-Path -LiteralPath $programDataController) {
    $rollbackControllerBackup = Join-Path $backup.FullName "controller-session-manager-version.py"
    if (Test-Path -LiteralPath $projectController) {
        Copy-Item -LiteralPath $projectController -Destination $rollbackControllerBackup -Force
    }
    Copy-Item -LiteralPath $programDataController -Destination $projectController -Force
    if (Test-Path -LiteralPath $programDataProfiles) {
        New-Item -ItemType Directory -Force -Path $projectProfiles | Out-Null
        Copy-Item -Path (Join-Path $programDataProfiles "*.json") -Destination $projectProfiles -Force
    }
}

$docker = Get-Command docker.exe -ErrorAction SilentlyContinue
if ($docker -and (Test-Path (Join-Path $productionRoot ".env.production"))) {
    Push-Location $productionRoot
    try {
        & $docker.Source compose -p llm-qoe-hp --env-file ".env.production" -f "docker-compose.yml" up -d --build api web
        if ($LASTEXITCODE -ne 0) { throw "Docker rollback rebuild failed." }
    } finally { Pop-Location }
}
Write-Host "Restored original files and rebuilt API/web from $($backup.FullName)"
