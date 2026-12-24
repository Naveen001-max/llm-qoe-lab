#requires -Version 5.1
$ErrorActionPreference = "Stop"
$script = Join-Path $PSScriptRoot "production\experiment-tools\scripts\START-ASUS-PARTICIPANT.ps1"
if (-not (Test-Path -LiteralPath $script)) { throw "ASUS startup script not found: $script" }
& $script
