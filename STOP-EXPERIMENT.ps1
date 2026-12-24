#requires -Version 5.1
$ErrorActionPreference = "Stop"
$script = Join-Path $PSScriptRoot "production\experiment-tools\scripts\STOP-EXPERIMENT.ps1"
if (-not (Test-Path -LiteralPath $script)) { throw "Stop script not found: $script" }
& $script
