$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root
if (-not (Test-Path ".env.production")) { throw "Run this script from the existing production directory; .env.production was not found." }
Write-Host "Installing measurement tools in the existing WSL2 Ubuntu distribution..."
$Distros = @(wsl.exe --list --quiet | ForEach-Object { ($_ -replace "`0", "").Trim() } | Where-Object { $_ -match "^Ubuntu" })
if ($Distros.Count -gt 0) {
  $UbuntuDistro = $Distros[0]
  $WslScript = (Resolve-Path ".\gateway\install_wsl2_tools.sh").Path -replace "\\", "/"
  if ($WslScript -match "^([A-Za-z]):(.*)$") { $WslScript = "/mnt/$($Matches[1].ToLower())$($Matches[2])" }
  wsl.exe -d $UbuntuDistro -u root -- bash $WslScript
} else { Write-Warning "No Ubuntu WSL distribution was detected; gateway and inference still run in the Docker WSL2 Linux network namespace." }
if (Get-Command winget -ErrorAction SilentlyContinue) {
  try { winget install --id WiresharkFoundation.Wireshark --exact --silent --accept-package-agreements --accept-source-agreements } catch { Write-Warning "Windows Wireshark installation was skipped; tshark is installed in WSL2 and gateway container." }
}
Write-Host "Validating Compose configuration without displaying environment values..."
docker compose --env-file .env.production config -q
Write-Host "Building the existing API, web and local gateway images..."
docker compose --env-file .env.production build api web gateway
Write-Host "Starting the existing deployment plus the local inference/gateway services..."
docker compose --env-file .env.production up -d --wait --wait-timeout 1800 postgres redis ollama iperf3-server gateway api web caddy prometheus grafana
Write-Host "Running local network-path smoke test..."
docker compose --env-file .env.production exec -T gateway sh /opt/qoe-gateway/verify_local_path.sh
Write-Host "Checking service state..."
docker compose --env-file .env.production ps
Write-Host "Patch applied to the existing Compose project. No volumes were deleted and no database reset was run."
Write-Host "Next validation: .\ops\verify_full_lab.ps1"
