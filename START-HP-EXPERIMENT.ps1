#requires -Version 5.1
$ErrorActionPreference = "Stop"
$script = Join-Path $PSScriptRoot "production\experiment-tools\scripts\START-HP-EXPERIMENT.ps1"
if (-not (Test-Path -LiteralPath $script)) { throw "HP startup script not found: $script" }
& $script
