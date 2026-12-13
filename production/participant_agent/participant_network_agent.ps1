param(
    [Parameter(Mandatory = $true)][string]$Server,
    [Parameter(Mandatory = $false)][string]$PairCode,
    [Parameter(Mandatory = $false)][ValidateRange(2,30)][int]$IntervalSeconds = 5
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$Server = $Server.Trim()
if ($Server -notmatch '^https?://') {
    $Server = "http://" + $Server
}

$ParsedServer = $null
if (-not [Uri]::TryCreate($Server, [UriKind]::Absolute, [ref]$ParsedServer) -or
    $ParsedServer.Scheme -notin @("http", "https")) {
    throw "Invalid server address. Use localhost:8088 or an HTTP/HTTPS URL."
}
$BaseUrl = $Server.TrimEnd("/")
if ([string]::IsNullOrWhiteSpace($PairCode)) {
    $PairCode = Read-Host "Enter the one-time participant pairing code"
}
if ([string]::IsNullOrWhiteSpace($PairCode)) {
    throw "A one-time pairing code is required."
}

function Convert-ToNumber($Value) {
    if ([string]::IsNullOrWhiteSpace([string]$Value)) { return $null }
    $match = [regex]::Match(([string]$Value).Replace(",", "."), "-?\d+(?:\.\d+)?")
    if ($match.Success) { return [double]$match.Value }
    return $null
}

function Get-NetshField([string]$Text, [string]$Label) {
    $pattern = "(?im)^\s*" + [regex]::Escape($Label) + "\s*:\s*(.*?)\s*$"
    $match = [regex]::Match($Text, $pattern)
    if ($match.Success) { return $match.Groups[1].Value.Trim() }
    return $null
}

function Get-WifiDiagnostics {
    try {
        $text = (& netsh.exe wlan show interfaces 2>$null | Out-String)
        if ([string]::IsNullOrWhiteSpace($text)) {
            return [ordered]@{ available = $false; reason = "netsh_wlan_unavailable"; ssid_collected = $false; bssid_collected = $false }
        }
        $signal = Convert-ToNumber (Get-NetshField $text "Signal")
        $channel = Convert-ToNumber (Get-NetshField $text "Channel")
        $rx = Convert-ToNumber (Get-NetshField $text "Receive rate (Mbps)")
        $tx = Convert-ToNumber (Get-NetshField $text "Transmit rate (Mbps)")
        $band = Get-NetshField $text "Band"
        if ($band -match "2\.4") { $band = "2.4GHz" }
        elseif ($band -match "5") { $band = "5GHz" }
        elseif ($band -match "6") { $band = "6GHz" }
        elseif ($channel -ge 32 -and $channel -le 177) { $band = "5GHz" }
        else { $band = $null }

        $radioType = Get-NetshField $text "Radio type"
        $channelValue = $null
        if ($null -ne $channel) { $channelValue = [int]$channel }
        return [ordered]@{
            available = $true
            signal_percent = $signal
            radio_type = $radioType
            channel = $channelValue
            frequency_band = $band
            receive_rate_mbps = $rx
            transmit_rate_mbps = $tx
            measurement_source = "netsh wlan show interfaces"
            ssid_collected = $false
            bssid_collected = $false
        }
    } catch {
        return [ordered]@{ available = $false; reason = "wlan_query_failed"; ssid_collected = $false; bssid_collected = $false }
    }
}

function Get-LongProperty($Object, [string]$Name) {
    $value = $Object.$Name
    if ($null -eq $value) { return [long]0 }
    return [long]$value
}

function Convert-LinkSpeedToMbps([string]$Value) {
    if ([string]::IsNullOrWhiteSpace($Value)) { return $null }
    if ($Value -match "([\d.]+)\s*Gbps") { return [math]::Round(([double]$Matches[1] * 1000), 3) }
    if ($Value -match "([\d.]+)\s*Mbps") { return [double]$Matches[1] }
    if ($Value -match "([\d.]+)\s*Kbps") { return [math]::Round(([double]$Matches[1] / 1000), 4) }
    return $null
}

$PreviousCounters = @{}
function Get-InterfaceSnapshot {
    $nowMonoMs = [System.Diagnostics.Stopwatch]::GetTimestamp() * 1000.0 / [System.Diagnostics.Stopwatch]::Frequency
    $route = Get-NetRoute -DestinationPrefix "0.0.0.0/0" -ErrorAction SilentlyContinue |
        Sort-Object RouteMetric | Select-Object -First 1
    $defaultAdapter = $null
    if ($null -ne $route) {
        $defaultAdapter = Get-NetAdapter -InterfaceIndex $route.InterfaceIndex -ErrorAction SilentlyContinue |
            Select-Object -First 1
    }

    $adapters = @(Get-NetAdapter -ErrorAction SilentlyContinue |
        Where-Object { $_.Status -eq "Up" -and $_.Name -notmatch "Loopback" })
    $interfaceRows = @()
    foreach ($adapter in $adapters) {
        try {
            $counter = Get-NetAdapterStatistics -Name $adapter.Name -ErrorAction Stop
            $sent = Get-LongProperty $counter "SentBytes"
            $received = Get-LongProperty $counter "ReceivedBytes"
            $previous = $PreviousCounters[$adapter.Name]
            $sentDelta = $null
            $receivedDelta = $null
            $txRate = $null
            $rxRate = $null
            if ($null -ne $previous) {
                $elapsed = [math]::Max(0.001, ($nowMonoMs - $previous.AtMonoMs) / 1000.0)
                $sentDelta = [math]::Max(0, $sent - $previous.Sent)
                $receivedDelta = [math]::Max(0, $received - $previous.Received)
                $txRate = [math]::Round(($sentDelta * 8 / $elapsed / 1000000), 4)
                $rxRate = [math]::Round(($receivedDelta * 8 / $elapsed / 1000000), 4)
            }
            $PreviousCounters[$adapter.Name] = @{ AtMonoMs = $nowMonoMs; Sent = $sent; Received = $received }

            $interfaceType = "other"
            if ($adapter.Name -match "Wi-?Fi|Wireless|WLAN" -or $adapter.InterfaceDescription -match "Wireless|802\.11") {
                $interfaceType = "wifi"
            } elseif ($adapter.Name -match "Ethernet" -or $adapter.InterfaceDescription -match "Ethernet|Gigabit") {
                $interfaceType = "ethernet"
            }

            $interfaceRows += [pscustomobject][ordered]@{
                name = $adapter.Name
                interface_type = $interfaceType
                is_up = $true
                hardware_interface = [bool]$adapter.HardwareInterface
                link_speed_mbps = (Convert-LinkSpeedToMbps ([string]$adapter.LinkSpeed))
                link_speed_reported = [string]$adapter.LinkSpeed
                mtu = $adapter.MtuSize
                bytes_sent_total = $sent
                bytes_received_total = $received
                bytes_sent_delta = $sentDelta
                bytes_received_delta = $receivedDelta
                tx_traffic_rate_mbps = $txRate
                rx_traffic_rate_mbps = $rxRate
                packets_sent = (Get-LongProperty $counter "SentUnicastPackets")
                packets_received = (Get-LongProperty $counter "ReceivedUnicastPackets")
                errors_in = (Get-LongProperty $counter "ReceivedPacketErrors")
                errors_out = (Get-LongProperty $counter "OutboundPacketErrors")
                drops_in = (Get-LongProperty $counter "ReceivedDiscardedPackets")
                drops_out = (Get-LongProperty $counter "OutboundDiscardedPackets")
            }
        } catch {
            continue
        }
    }

    $primary = $null
    if ($null -ne $defaultAdapter -and $defaultAdapter.HardwareInterface) {
        $primary = $interfaceRows | Where-Object { $_.name -eq $defaultAdapter.Name } | Select-Object -First 1
    }
    if ($null -eq $primary -and $interfaceRows.Count -gt 0) {
        $physicalRows = @($interfaceRows | Where-Object { $_.hardware_interface })
        if ($physicalRows.Count -gt 0) {
            $primary = $physicalRows | Sort-Object @{Expression={ $_.bytes_sent_total + $_.bytes_received_total };Descending=$true} | Select-Object -First 1
        } else {
            $primary = $interfaceRows | Sort-Object @{Expression={ $_.bytes_sent_total + $_.bytes_received_total };Descending=$true} | Select-Object -First 1
        }
    }

    $defaultInterfaceName = $null
    if ($defaultAdapter) { $defaultInterfaceName = $defaultAdapter.Name }
    $wifi = Get-WifiDiagnostics
    return [ordered]@{
        default_route_interface = $defaultInterfaceName
        primary_interface = $primary
        active_interfaces = $interfaceRows
        wifi = $wifi
        interface_count = $interfaceRows.Count
        measurement_source = "Windows Get-NetAdapter and Get-NetAdapterStatistics"
    }
}

function Get-IcmpBurstMeasurement([string]$HostName, [int]$Count = 5) {
    if ([string]::IsNullOrWhiteSpace($HostName)) {
        return [ordered]@{ available = $false; reason = "no_ping_target" }
    }
    $startedAt = [DateTimeOffset]::UtcNow
    try {
        $replies = @(Test-Connection -ComputerName $HostName -Count $Count -ErrorAction SilentlyContinue)
        $rtts = @($replies | ForEach-Object {
            $replyTime = $_.ResponseTime
            if ($null -eq $replyTime) { $replyTime = $_.Latency }
            if ($null -ne $replyTime) { [double]$replyTime }
        })
        $received = $rtts.Count
        $loss = [math]::Round((($Count - $received) / [double]$Count) * 100, 2)
        $mean = $null
        $minimum = $null
        $maximum = $null
        $stddev = $null
        $meanAbsDelta = $null
        if ($received -gt 0) {
            $mean = [math]::Round((($rtts | Measure-Object -Average).Average), 3)
            $minimum = [math]::Round((($rtts | Measure-Object -Minimum).Minimum), 3)
            $maximum = [math]::Round((($rtts | Measure-Object -Maximum).Maximum), 3)
            if ($received -gt 1) {
                $variance = 0.0
                for ($i = 0; $i -lt $received; $i++) { $variance += [math]::Pow(($rtts[$i] - $mean), 2) }
                $stddev = [math]::Round([math]::Sqrt($variance / ($received - 1)), 3)
                $deltas = @()
                for ($i = 1; $i -lt $received; $i++) { $deltas += [math]::Abs($rtts[$i] - $rtts[$i - 1]) }
                $meanAbsDelta = [math]::Round((($deltas | Measure-Object -Average).Average), 3)
            }
        }
        return [ordered]@{
            available = $true
            target_host = $HostName
            measured_at = $startedAt.ToString("o")
            probe_protocol = "ICMP"
            probes_sent = $Count
            probes_received = $received
            packet_loss_pct = $loss
            rtt_mean_ms = $mean
            rtt_min_ms = $minimum
            rtt_max_ms = $maximum
            rtt_stddev_ms = $stddev
            mean_abs_consecutive_rtt_delta_ms = $meanAbsDelta
            rtt_samples_ms = $rtts
            interpretation_note = "ICMP non-response can also reflect target or firewall filtering; interpret as ICMP probe loss, not unconditional application packet loss. Mean absolute RTT delta is an ICMP variation statistic, not RFC UDP jitter."
        }
    } catch {
        return [ordered]@{ available = $false; reason = "icmp_probe_failed"; target_host = $HostName; probes_sent = $Count }
    }
}

function Get-IperfSummary([string]$Executable, [string]$HostName, [int]$Port, [bool]$Udp, [string]$Bitrate, [bool]$Reverse = $false) {
    $arguments = @("-c", $HostName, "-p", "$Port", "-t", "3", "-J")
    if ($Reverse -and -not $Udp) { $arguments += "-R" }
    if ($Udp) { $arguments += @("-u", "-b", $Bitrate) }
    try {
        $raw = & $Executable @arguments 2>$null
        $exitCode = $LASTEXITCODE
        $text = ($raw -join "`n")
        $start = $text.IndexOf("{")
        if ($exitCode -ne 0 -or $start -lt 0) {
            return [ordered]@{ available = $false; reason = "iperf3_test_failed"; exit_code = $exitCode }
        }
        $data = $text.Substring($start) | ConvertFrom-Json
        $summary = $data.end.sum_received
        if ($null -eq $summary) { $summary = $data.end.sum }
        if ($null -eq $summary) { $summary = $data.end.sum_sent }
        if ($Udp) {
            return [ordered]@{
                available = $true
                direction = "udp_client_to_server"
                jitter_ms = $summary.jitter_ms
                lost_packets = $summary.lost_packets
                packets = $summary.packets
                packet_loss_pct = $summary.lost_percent
                throughput_mbps = if ($null -ne $summary.bits_per_second) { [math]::Round(([double]$summary.bits_per_second / 1000000), 4) } else { $null }
                bits_per_second = $summary.bits_per_second
                duration_seconds = 3
            }
        }
        $throughput = $null
        if ($null -ne $summary.bits_per_second) {
            $throughput = [math]::Round(([double]$summary.bits_per_second / 1000000), 4)
        }
        return [ordered]@{ available = $true; direction = if ($Reverse) { "tcp_download_to_client" } else { "tcp_upload_from_client" }; throughput_mbps = $throughput; bits_per_second = $summary.bits_per_second; duration_seconds = 3 }
    } catch {
        return [ordered]@{ available = $false; reason = "iperf3_test_unavailable" }
    }
}

function Get-ActiveNetworkTests([string]$PingHost, $PairConfiguration, [string]$Phase) {
    $result = [ordered]@{
        phase = $Phase
        measured_at = [DateTimeOffset]::UtcNow.ToString("o")
        note = "Short active tests are run at session start and near session end, not continuously during LLM interaction."
        icmp_burst = (Get-IcmpBurstMeasurement $PingHost 5)
    }
    $target = [string]$PairConfiguration.iperf3_target_host
    if ([string]::IsNullOrWhiteSpace($target)) {
        $result.iperf3 = [ordered]@{ available = $false; reason = "participant_network_iperf3_host_not_configured" }
        return $result
    }
    $command = Get-Command "iperf3.exe" -ErrorAction SilentlyContinue
    if ($null -eq $command) { $command = Get-Command "iperf3" -ErrorAction SilentlyContinue }
    if ($null -eq $command) {
        $result.iperf3 = [ordered]@{ available = $false; reason = "iperf3_not_installed"; target_host = $target }
        return $result
    }
    $port = [int]$PairConfiguration.iperf3_target_port
    $bitrate = [string]$PairConfiguration.iperf3_udp_bitrate
    $result.iperf3 = [ordered]@{
        target_host = $target
        target_port = $port
        tcp_upload = (Get-IperfSummary $command.Source $target $port $false $bitrate $false)
        tcp_download = (Get-IperfSummary $command.Source $target $port $false $bitrate $true)
        udp = (Get-IperfSummary $command.Source $target $port $true $bitrate $false)
    }
    return $result
}

$PairBody = @{ pairing_code = $PairCode } | ConvertTo-Json -Compress
try {
    $PairResult = Invoke-RestMethod -Uri "$BaseUrl/api/participant/network-agent/pair" `
        -Method Post -ContentType "application/json" -Body $PairBody -TimeoutSec 15
} catch {
    throw "Pairing failed. Check that the code is current and the platform URL is correct. $($_.Exception.Message)"
}
if ([string]::IsNullOrWhiteSpace([string]$PairResult.access_token)) {
    throw "The platform did not return a participant network-agent token."
}

$Token = [string]$PairResult.access_token
$ExpiresAt = [DateTimeOffset]::Parse([string]$PairResult.expires_at).UtcDateTime
$Headers = @{ Authorization = "Bearer $Token" }
$ParsedServer = [Uri]$BaseUrl

# WINDOWS MONOTONIC CLOCK SYNC
function Get-ClockSync {
    $samples = @()
    for ($i = 0; $i -lt 5; $i++) {
        $clientSendUtc = [DateTimeOffset]::UtcNow
        $monoStart = [System.Diagnostics.Stopwatch]::GetTimestamp()
        try {
            $clock = Invoke-RestMethod -Uri "$BaseUrl/api/participant/network-agent/clock" `
                -Method Get -Headers $Headers -TimeoutSec 10
            $monoEnd = [System.Diagnostics.Stopwatch]::GetTimestamp()
            $clientReceiveUtc = [DateTimeOffset]::UtcNow

            $serverReceiveUtc = [DateTimeOffset]::Parse([string]$clock.server_received_utc).ToUniversalTime()
            $serverSendUtc = [DateTimeOffset]::Parse([string]$clock.server_sent_utc).ToUniversalTime()
            $roundTripMs = ($monoEnd - $monoStart) * 1000.0 / [System.Diagnostics.Stopwatch]::Frequency
            $serverProcessingMs = ($serverSendUtc.UtcDateTime.Ticks - $serverReceiveUtc.UtcDateTime.Ticks) / [double][TimeSpan]::TicksPerMillisecond
            $clientMidTicks = ($clientSendUtc.UtcDateTime.Ticks + $clientReceiveUtc.UtcDateTime.Ticks) / 2.0
            $serverMidTicks = ($serverReceiveUtc.UtcDateTime.Ticks + $serverSendUtc.UtcDateTime.Ticks) / 2.0
            $offsetMs = ($serverMidTicks - $clientMidTicks) / [double][TimeSpan]::TicksPerMillisecond
            $uncertaintyMs = [math]::Max(0, ($roundTripMs - $serverProcessingMs) / 2.0)

            $samples += [pscustomobject]@{
                offset_ms_server_minus_client = $offsetMs
                uncertainty_ms = $uncertaintyMs
                round_trip_ms = $roundTripMs
                server_processing_ms = $serverProcessingMs
                client_send_utc = $clientSendUtc.ToString("o")
                client_receive_utc = $clientReceiveUtc.ToString("o")
                server_received_utc = $serverReceiveUtc.ToString("o")
                server_sent_utc = $serverSendUtc.ToString("o")
            }
        } catch {
            # Keep successful probes; a failed sample does not invalidate the set.
        }
    }

    if ($samples.Count -eq 0) {
        return [ordered]@{
            available = $false
            source = "authenticated_api_four_timestamp_exchange"
            reason = "all_clock_probes_failed"
            measured_at_utc = [DateTimeOffset]::UtcNow.ToString("o")
        }
    }

    $best = $samples | Sort-Object uncertainty_ms, round_trip_ms | Select-Object -First 1
    return [ordered]@{
        available = $true
        source = "authenticated_api_four_timestamp_exchange"
        method = "server_client_midpoint_with_server_processing_subtracted_from_rtt"
        offset_ms_server_minus_client = [math]::Round($best.offset_ms_server_minus_client, 3)
        uncertainty_ms = [math]::Round($best.uncertainty_ms, 3)
        round_trip_ms = [math]::Round($best.round_trip_ms, 3)
        server_processing_ms = [math]::Round($best.server_processing_ms, 3)
        successful_samples = $samples.Count
        attempted_samples = 5
        measured_at_utc = [DateTimeOffset]::UtcNow.ToString("o")
        best_sample = $best
        limitation = "Uncertainty is a conservative upper bound based on residual round-trip time, assuming non-negative network transit times; path asymmetry is not measured."
    }
}

$PingHost = $ParsedServer.DnsSafeHost
$ClockSync = Get-ClockSync
$LastClockSyncMonoMs = [System.Diagnostics.Stopwatch]::GetTimestamp() * 1000.0 / [System.Diagnostics.Stopwatch]::Frequency
$StartupTests = Get-ActiveNetworkTests $PingHost $PairResult "baseline_before_experiment"

Write-Host "Paired with the participant experiment session."
Write-Host "Collecting Windows adapter counters and Wi-Fi radio diagnostics. SSID, BSSID and MAC addresses are not collected."
Write-Host ("Baseline active tests: " + ($StartupTests | ConvertTo-Json -Depth 8 -Compress))
Write-Host "Sampling adapter statistics every $IntervalSeconds seconds and running five-packet ICMP bursts every 30 seconds. Press Ctrl+C to stop."

$SampleCount = 0
$LastPingAtMonoMs = [System.Diagnostics.Stopwatch]::GetTimestamp() * 1000.0 / [System.Diagnostics.Stopwatch]::Frequency
$LatestPing = $StartupTests.icmp_burst
$FinalTests = $null
$FinalTestsCompleted = $false
$FinalTestsUploaded = $false

while ([DateTime]::UtcNow -lt $ExpiresAt) {
    $now = [DateTimeOffset]::UtcNow
    $nowMonoMs = [System.Diagnostics.Stopwatch]::GetTimestamp() * 1000.0 / [System.Diagnostics.Stopwatch]::Frequency
    $remainingSeconds = ($ExpiresAt - [DateTime]::UtcNow).TotalSeconds
    if ($null -eq $LatestPing -or (($nowMonoMs - $LastPingAtMonoMs) / 1000.0) -ge 30) {
        $LatestPing = Get-IcmpBurstMeasurement $PingHost 5
        $LastPingAtMonoMs = [System.Diagnostics.Stopwatch]::GetTimestamp() * 1000.0 / [System.Diagnostics.Stopwatch]::Frequency
    }
    if (-not $FinalTestsCompleted -and $remainingSeconds -le 60 -and $remainingSeconds -gt 12) {
        $FinalTests = Get-ActiveNetworkTests $PingHost $PairResult "near_end_after_experiment"
        $LatestPing = $FinalTests.icmp_burst
        $LastPingAtMonoMs = [System.Diagnostics.Stopwatch]::GetTimestamp() * 1000.0 / [System.Diagnostics.Stopwatch]::Frequency
        $FinalTestsCompleted = $true
    }

    if (($nowMonoMs - $LastClockSyncMonoMs) / 1000.0 -ge 60) {
        $ClockSync = Get-ClockSync
        $LastClockSyncMonoMs = [System.Diagnostics.Stopwatch]::GetTimestamp() * 1000.0 / [System.Diagnostics.Stopwatch]::Frequency
    }
    $now = [DateTimeOffset]::UtcNow
    $nowMonoMs = [System.Diagnostics.Stopwatch]::GetTimestamp() * 1000.0 / [System.Diagnostics.Stopwatch]::Frequency
    $Sample = [ordered]@{
        agent_version = "1.2.0"
        operating_system = [System.Environment]::OSVersion.VersionString
        sampled_at = $now.ToString("o")
        client_monotonic_ms = [math]::Round($nowMonoMs, 3)
        clock_sync = $ClockSync
        sample_interval_seconds = $IntervalSeconds
        interface = (Get-InterfaceSnapshot)
        icmp_burst = $LatestPing
        icmp_burst_age_seconds = [math]::Round((($nowMonoMs - $LastPingAtMonoMs) / 1000.0), 2)
    }
    if ($SampleCount -eq 0) { $Sample.active_tests = $StartupTests }
    if ($FinalTestsCompleted -and $null -ne $FinalTests -and -not $FinalTestsUploaded) { $Sample.active_tests_near_end = $FinalTests }

    $Body = @{ sample = $Sample } | ConvertTo-Json -Depth 10 -Compress
    try {
        $null = Invoke-RestMethod -Uri "$BaseUrl/api/participant/network-agent/samples" `
            -Method Post -ContentType "application/json" -Headers $Headers -Body $Body -TimeoutSec 15
        if ($Sample.Contains("active_tests_near_end")) { $FinalTestsUploaded = $true }
        $SampleCount++
        $Primary = $Sample.interface.primary_interface
        $Name = if ($Primary) { $Primary.name } else { "adapter unknown" }
        $Type = if ($Primary) { $Primary.interface_type } else { "unknown" }
        $Speed = if ($Primary -and $null -ne $Primary.link_speed_mbps) { $Primary.link_speed_mbps } else { "N/A" }
        $Signal = if ($Sample.interface.wifi -and $null -ne $Sample.interface.wifi.signal_percent) { $Sample.interface.wifi.signal_percent } else { "N/A" }
        Write-Host "Samples $SampleCount | $Name | $Type | link $Speed Mbps | Wi-Fi signal $Signal%"
    } catch {
        $status = $null
        try { $status = [int]$_.Exception.Response.StatusCode } catch {}
        if ($status -in @(401, 403, 410)) {
            Write-Host "Agent stopped: participant token expired, session ended or consent is no longer active."
            break
        }
        Write-Warning "Sample upload failed: $($_.Exception.Message)"
    }
    Start-Sleep -Seconds $IntervalSeconds
}

Write-Host "Agent finished. Samples uploaded: $SampleCount"

