#requires -Version 5.1
$ErrorActionPreference = "Stop"
$address = "192.168.50.1"
$peer = "192.168.50.2"
$port = 5202
$identity = [Security.Principal.WindowsIdentity]::GetCurrent().Name

$ipRow = Get-NetIPAddress -AddressFamily IPv4 -IPAddress $address -ErrorAction SilentlyContinue |
    Select-Object -First 1
if (-not $ipRow) { throw "ASUS direct-Ethernet address $address is not assigned." }
$adapter = Get-NetAdapter -InterfaceIndex $ipRow.InterfaceIndex -ErrorAction Stop
if ($adapter.Status -ne "Up" -or -not $adapter.HardwareInterface -or
    $adapter.Name -match "Wi-?Fi|Wireless|WLAN" -or
    $adapter.InterfaceDescription -match "Wireless|802\.11") {
    throw "The adapter carrying $address is not an active physical Ethernet adapter."
}
$route = Find-NetRoute -RemoteIPAddress $peer -ErrorAction Stop | Select-Object -First 1
if (-not $route -or $route.InterfaceIndex -ne $adapter.ifIndex) {
    throw "The route to HP $peer does not use the ASUS direct-Ethernet adapter."
}

$aclText = (& netsh.exe http show urlacl "url=http://$address`:$port/" 2>&1 | Out-String)
$urlPresent = $aclText -match [regex]::Escape("http://$address`:$port/")
$userPresent = $aclText -match [regex]::Escape($identity)
if ($urlPresent -and -not $userPresent) {
    & netsh.exe http delete urlacl "url=http://$address`:$port/" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "An existing ASUS relay URL reservation belongs to another account and could not be replaced." }
    $urlPresent = $false
}
if (-not $urlPresent) {
    & netsh.exe http add urlacl "url=http://$address`:$port/" "user=$identity" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Could not reserve the ASUS relay URL. Run this script as Administrator." }
}

Get-NetFirewallRule -DisplayName "LLM-QoE-ASUS-Physical-LAN-iperf3" -ErrorAction SilentlyContinue |
    Remove-NetFirewallRule -ErrorAction SilentlyContinue
New-NetFirewallRule -DisplayName "LLM-QoE-ASUS-Physical-LAN-iperf3" `
    -Direction Inbound -Action Allow -Protocol TCP -LocalPort 5201,5202 `
    -RemoteAddress $peer -Profile Any | Out-Null

Write-Host "ASUS direct-Ethernet relay is configured:"
Write-Host "  Local: $address"
Write-Host "  HP peer: $peer"
Write-Host "  iPerf3: TCP/$((5201))"
Write-Host "  Relay: TCP/$port"
