#requires -Version 5.1
$ErrorActionPreference = "Stop"
$toolsRoot = Split-Path $PSScriptRoot -Parent
$productionRoot = Split-Path $toolsRoot -Parent
$agent = Join-Path $productionRoot "participant_agent\participant_network_agent.ps1"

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

if (-not (Test-Path -LiteralPath $agent)) { throw "Participant agent not found: $agent" }
& (Join-Path $PSScriptRoot "SETUP-ASUS-RELAY.ps1")

$iperf = Get-Command iperf3.exe -ErrorAction SilentlyContinue
if (-not $iperf) { $iperf = Get-Command iperf3 -ErrorAction SilentlyContinue }
if (-not $iperf) { throw "iperf3 is not available on ASUS PATH." }

if (-not (Test-NetConnection -ComputerName "192.168.50.2" -Port 8088 -InformationLevel Quiet)) {
    throw "Cannot reach the HP API at 192.168.50.2:8088 over direct Ethernet."
}
if (-not (Test-NetConnection -ComputerName "192.168.50.2" -Port 8091 -InformationLevel Quiet)) {
    throw "Cannot reach the HP Windows controller at 192.168.50.2:8091 over direct Ethernet."
}
try {
    $null = Invoke-RestMethod -Uri "http://192.168.50.2:8088/health/ready" -TimeoutSec 5
} catch {
    throw "The HP research API is not healthy at http://192.168.50.2:8088/health/ready."
}

Write-Host ""
Write-Host "Direct-Ethernet checks passed. Enter the one-time pairing code when prompted."
Write-Host "Keep this PowerShell window open for the participant session."
& $agent -Server "http://192.168.50.2:8088"
