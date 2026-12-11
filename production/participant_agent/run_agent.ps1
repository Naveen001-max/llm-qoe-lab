param(
    [Parameter(Mandatory = $true)][string]$Server,
    [Parameter(Mandatory = $false)][string]$PairCode
)
$ErrorActionPreference = "Stop"
$script = Join-Path $PSScriptRoot "participant_network_agent.ps1"
if ([string]::IsNullOrWhiteSpace($PairCode)) {
    & $script -Server $Server
} else {
    & $script -Server $Server -PairCode $PairCode
}
