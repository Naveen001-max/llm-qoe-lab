#requires -Version 5.1
$ErrorActionPreference = "Stop"
$toolsRoot = Split-Path $PSScriptRoot -Parent
$productionRoot = Split-Path $toolsRoot -Parent
$patchBundleRoot = Join-Path $toolsRoot "patches"
$patchRoot = Join-Path $patchBundleRoot "participant_agent"

$sourceAgent = Join-Path $patchRoot "participant_network_agent.ps1"
$sourceReadme = Join-Path $patchRoot "README.md"
$targetAgent = Join-Path $productionRoot "participant_agent\participant_network_agent.ps1"
$targetReadme = Join-Path $productionRoot "participant_agent\README.md"
foreach ($path in @($sourceAgent,$sourceReadme,$targetAgent,$targetReadme)) {
    if (-not (Test-Path -LiteralPath $path)) { throw "Required participant-agent file not found: $path" }
}

$backupRoot = Join-Path $productionRoot ("backups\participant-agent-only-" + (Get-Date -Format "yyyyMMdd-HHmmss"))
New-Item -ItemType Directory -Force -Path $backupRoot | Out-Null
Copy-Item -LiteralPath $targetAgent -Destination (Join-Path $backupRoot "participant_network_agent.ps1") -Force
Copy-Item -LiteralPath $targetReadme -Destination (Join-Path $backupRoot "README.md") -Force
Copy-Item -LiteralPath $sourceAgent -Destination $targetAgent -Force
Copy-Item -LiteralPath $sourceReadme -Destination $targetReadme -Force
if (Test-Path -LiteralPath $patchBundleRoot) {
    Move-Item -LiteralPath $patchBundleRoot -Destination (Join-Path $backupRoot "patch-payload") -Force
}

Write-Host "Updated ASUS participant agent installed."
Write-Host "Backup and one-time patch payload: $backupRoot"
Write-Host "No Docker services or backend files were changed."
