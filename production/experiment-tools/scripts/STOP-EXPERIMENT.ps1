#requires -Version 5.1
$ErrorActionPreference = "Stop"
$controllerEnvPath = "C:\ProgramData\LLM-QoE-Windows-Controller\controller.env"
if (-not (Test-Path -LiteralPath $controllerEnvPath)) { throw "Controller environment file not found." }

$token = $null
foreach ($line in Get-Content -LiteralPath $controllerEnvPath) {
    if ($line -match '^\s*QOE_WINDOWS_AGENT_TOKEN\s*=\s*(.*?)\s*$') {
        $token = $Matches[1].Trim().Trim('"').Trim("'")
        break
    }
}
if ([string]::IsNullOrWhiteSpace($token)) { throw "QOE_WINDOWS_AGENT_TOKEN is missing from controller.env." }

$headers = @{ Authorization = "Bearer $token" }
$status = Invoke-RestMethod -Uri "http://127.0.0.1:8091/status" -Headers $headers -TimeoutSec 5
$sessionId = [string]$status.experiment_session.session_id

$body = @{ session_id = $sessionId; outcome = "manual_stop" } | ConvertTo-Json -Compress
try {
    $result = Invoke-RestMethod -Uri "http://127.0.0.1:8091/experiment/stop" `
        -Method Post -Headers $headers -ContentType "application/json" -Body $body -TimeoutSec 60
    if ($result.engine_idle -ne $true) { throw "Controller did not confirm SoftPerfect idle state." }
} catch {
    $httpStatus = $null
    try { $httpStatus = [int]$_.Exception.Response.StatusCode } catch {}
    if ($httpStatus -ne 404) { throw }
    $baseline = @{
        latency_ms = 0; jitter_ms = 0; loss_pct = 0; bandwidth_mbps = 0
    } | ConvertTo-Json -Compress
    $null = Invoke-RestMethod -Uri "http://127.0.0.1:8091/profile" `
        -Method Post -Headers $headers -ContentType "application/json" -Body $baseline -TimeoutSec 15
}

$final = Invoke-RestMethod -Uri "http://127.0.0.1:8091/status" -Headers $headers -TimeoutSec 5
if ([string]$final.state -notin @("idle", "stopped")) {
    throw "SoftPerfect is not idle after stop. Inspect controller status before continuing."
}
Write-Host "Experiment stop confirmed. SoftPerfect state: $($final.state)"
Write-Host "Outcome: $($final.experiment_session.outcome)"
