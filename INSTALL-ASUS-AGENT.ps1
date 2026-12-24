#requires -Version 5.1
$ErrorActionPreference = "Stop"
$script = Join-Path $PSScriptRoot "production\experiment-tools\scripts\INSTALL-ASUS-AGENT.ps1"
if (-not (Test-Path -LiteralPath $script)) { throw "ASUS agent installer not found: $script" }
& $script
