param(
    [Parameter(Mandatory = $true)][string]$Server,
    [Parameter(Mandatory = $false)][string]$PairCode,
    [Parameter(Mandatory = $false)][ValidateRange(2,30)][int]$IntervalSeconds = 5,
    [Parameter(Mandatory = $false)][string]$LanRelayBindAddress = "192.168.50.1",
    [Parameter(Mandatory = $false)][ValidateRange(1024,65535)][int]$LanRelayPort = 5202,
    [Parameter(Mandatory = $false)][string]$LanRelayAllowedPeer = "192.168.50.2",
    [Parameter(Mandatory = $false)][string]$Iperf3Path = "iperf3.exe",
    [Parameter(Mandatory = $false)][ValidateRange(1024,65535)][int]$Iperf3Port = 5201,
    [Parameter(Mandatory = $false)][string]$ControllerUrl = "http://192.168.50.2:8091"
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
$ControllerUrl = $ControllerUrl.TrimEnd("/")
if ($ControllerUrl -ne "http://192.168.50.2:8091") {
    throw "The controller endpoint is locked to the HP direct-Ethernet address http://192.168.50.2:8091."
}
if ($ParsedServer.DnsSafeHost -ne "192.168.50.2") {
    throw "Direct-Ethernet-only mode requires the participant API URL to use HP Ethernet IP 192.168.50.2 (for example http://192.168.50.2:8088). Wi-Fi, localhost and Tailscale addresses are not permitted."
}
if ($LanRelayBindAddress -ne "192.168.50.1" -or $LanRelayAllowedPeer -ne "192.168.50.2" -or $Iperf3Port -ne 5201 -or $LanRelayPort -ne 5202) {
    throw "This experiment build is locked to ASUS 192.168.50.1:5201/5202 and HP 192.168.50.2. Do not override these endpoints."
}

function Get-RequiredDirectEthernetAdapter([string]$Address) {
    $ip = @(Get-NetIPAddress -AddressFamily IPv4 -IPAddress $Address -ErrorAction SilentlyContinue |
        Where-Object { $_.IPAddress -eq $Address }) | Select-Object -First 1
    if ($null -eq $ip) { throw "Required direct-Ethernet IPv4 address $Address is not assigned on this computer." }
    $adapter = Get-NetAdapter -InterfaceIndex $ip.InterfaceIndex -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -eq $adapter -or $adapter.Status -ne "Up" -or -not $adapter.HardwareInterface) {
        throw "The adapter carrying $Address is not an active physical network adapter."
    }
    if ($adapter.Name -match "Wi-?Fi|Wireless|WLAN" -or $adapter.InterfaceDescription -match "Wireless|802\.11") {
        throw "The address $Address is assigned to a Wi-Fi adapter. Direct Ethernet is required; no fallback is allowed."
    }
    return $adapter
}

$DirectEthernetAdapter = Get-RequiredDirectEthernetAdapter $LanRelayBindAddress
$apiRoute = Find-NetRoute -RemoteIPAddress "192.168.50.2" -ErrorAction Stop | Select-Object -First 1
if ($null -eq $apiRoute -or $apiRoute.InterfaceIndex -ne $DirectEthernetAdapter.ifIndex) {
    throw "Windows routing to HP 192.168.50.2 does not select the ASUS direct-Ethernet adapter carrying $LanRelayBindAddress. Remove competing routes or disable the competing adapter before the experiment."
}
if ([string]::IsNullOrWhiteSpace($PairCode)) {
    $PairCode = Read-Host "Enter the one-time participant pairing code"
}
if ([string]::IsNullOrWhiteSpace($PairCode)) {
    throw "A one-time pairing code is required."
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
    $adapter = Get-RequiredDirectEthernetAdapter $LanRelayBindAddress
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
    $row = [pscustomobject][ordered]@{
        name = $adapter.Name
        interface_type = "ethernet"
        is_up = $true
        hardware_interface = $true
        ipv4_address = $LanRelayBindAddress
        interface_index = $adapter.ifIndex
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
    return [ordered]@{
        default_route_interface = $null
        primary_interface = $row
        active_interfaces = @($row)
        wifi = [ordered]@{ available = $false; reason = "excluded_by_direct_ethernet_only_experiment_scope"; collected = $false }
        interface_count = 1
        measurement_scope = "direct_ethernet_only"
        measurement_source = "Windows Get-NetAdapter and Get-NetAdapterStatistics bound by ASUS IPv4 $LanRelayBindAddress"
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

function Get-ActiveNetworkTests([string]$PingHost, $PairConfiguration, [string]$Phase) {
    $result = [ordered]@{
        phase = $Phase
        measured_at = [DateTimeOffset]::UtcNow.ToString("o")
        note = "ICMP reachability to the HP API host is sampled at session start and near session end. iPerf3 tests are run only by the HP direct-Ethernet collector at planned measurement points."
        icmp_burst = (Get-IcmpBurstMeasurement $PingHost 5)
    }
    $result.iperf3 = [ordered]@{
        available = $false
        reason = "participant_side_iperf_disabled_use_hp_direct_ethernet_collector"
        measurement_owner = "HP 192.168.50.2"
        target_host = "192.168.50.1"
        target_port = 5201
    }
    return $result
}

function Invoke-ControllerStop([string]$Outcome) {
    if (-not $PairResult.session_id) { return $false }
    $payload = @{
        session_id = [string]$PairResult.session_id
        outcome = $Outcome
    } | ConvertTo-Json -Compress
    for ($attempt = 1; $attempt -le 3; $attempt++) {
        try {
            $reply = Invoke-RestMethod -Uri "$ControllerUrl/experiment/stop" `
                -Method Post -ContentType "application/json" -Body $payload -TimeoutSec 60
            if ($reply.engine_idle -eq $true) {
                return $true
            }
        } catch {
            Write-Warning "Controller stop attempt $attempt failed: $($_.Exception.Message)"
        }
        Start-Sleep -Seconds 2
    }
    return $false
}

function Invoke-ControllerFinalize([double]$RemainingSecondsExact, [int]$AssignmentsTotal, [int]$AssignmentsCompleted, [string]$CompletedAtUtc) {
    if (-not $PairResult.session_id) { return $false }
    $payload = @{
        session_id = [string]$PairResult.session_id
        remaining_seconds_exact = $RemainingSecondsExact
        assignments_total = $AssignmentsTotal
        assignments_completed = $AssignmentsCompleted
        all_assigned_tasks_completed_at = $CompletedAtUtc
    } | ConvertTo-Json -Compress
    try {
        $null = Invoke-RestMethod -Uri "$ControllerUrl/experiment/finalize" `
            -Method Post -ContentType "application/json" -Body $payload -TimeoutSec 15
        return $true
    } catch {
        Write-Warning "Could not request the final HP iPerf3 batch: $($_.Exception.Message)"
        return $false
    }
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
if ([string]::IsNullOrWhiteSpace([string]$PairResult.session_id) -or
    [string]::IsNullOrWhiteSpace([string]$PairResult.started_at)) {
    throw "The platform pairing response is missing experiment session lifecycle fields. Deploy the matching backend update first."
}
$ControllerSessionStarted = $false
$ControllerStopSent = $false
$StopOutcome = $null
$FinalIperf3Requested = $false
$FinalIperf3Uploaded = $false
$FinalIperf3RequestAt = $null

# Start native iPerf3 server on the ASUS physical Ethernet address only.
$iperfCommand = Get-Command $Iperf3Path -ErrorAction SilentlyContinue
if ($null -eq $iperfCommand -or [string]::IsNullOrWhiteSpace($iperfCommand.Source)) {
    throw "Native iperf3 executable not found ($Iperf3Path). Install iperf3 on ASUS or pass -Iperf3Path with its full path."
}
$Iperf3Path = $iperfCommand.Source
$existingIperfListener = @(Get-NetTCPConnection -State Listen -LocalPort $Iperf3Port -ErrorAction SilentlyContinue |
    Where-Object { $_.LocalAddress -eq $LanRelayBindAddress -or $_.LocalAddress -eq "0.0.0.0" })
if ($existingIperfListener.Count -gt 0) {
    throw "TCP port $Iperf3Port is already listening on ASUS. Stop the existing iPerf3/server process before starting this agent; the agent will not reuse an unverified listener."
}
$iperfStdout = Join-Path $env:TEMP "llm-qoe-asus-iperf3-server-$Iperf3Port.log"
$iperfStderr = Join-Path $env:TEMP "llm-qoe-asus-iperf3-server-$Iperf3Port-error.log"
$IperfServerProcess = Start-Process -FilePath $Iperf3Path -ArgumentList @("-s", "-B", $LanRelayBindAddress, "-p", "$Iperf3Port") `
    -WindowStyle Hidden -PassThru -RedirectStandardOutput $iperfStdout -RedirectStandardError $iperfStderr
$iperfListening = $false
for ($wait = 0; $wait -lt 30; $wait++) {
    Start-Sleep -Milliseconds 300
    if ($IperfServerProcess.HasExited) {
        throw "ASUS iPerf3 server exited during startup. Check $iperfStderr"
    }
    $listeners = @(Get-NetTCPConnection -State Listen -LocalPort $Iperf3Port -ErrorAction SilentlyContinue |
        Where-Object { $_.LocalAddress -eq $LanRelayBindAddress })
    if ($listeners.Count -gt 0) { $iperfListening = $true; break }
}
if (-not $iperfListening) {
    try { Stop-Process -Id $IperfServerProcess.Id -Force -ErrorAction SilentlyContinue } catch {}
    throw "ASUS iPerf3 did not bind to $LanRelayBindAddress`:$Iperf3Port. Check firewall, address assignment and $iperfStderr"
}
Write-Host "Native iPerf3 server listening only on $LanRelayBindAddress`:$Iperf3Port (PID $($IperfServerProcess.Id))."

# HP -> ASUS physical-LAN measurement relay. The API bearer token remains in
# this ASUS process; the HP collector never receives or stores platform credentials.
$LanRelayListener = $null
$LanRelayPending = $null
$LanRelayQueue = [System.Collections.Generic.Queue[object]]::new()

# Durable append-only relay spool. HTTP 202 is returned only after a batch has
# been flushed to disk. Entries remain pending until the backend confirms the
# exact batch IDs were committed to PhysicalLanIperf3Batch.
$LanRelaySpoolRoot = Join-Path $env:ProgramData "LLM-QoE-Participant-Agent"
$LanRelaySpoolPath = Join-Path $LanRelaySpoolRoot "physical-iperf3-pending.jsonl"
$LanRelayAckPath = Join-Path $LanRelaySpoolRoot "physical-iperf3-acknowledged.jsonl"
New-Item -ItemType Directory -Path $LanRelaySpoolRoot -Force | Out-Null
$LanRelayAcked = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)

if (Test-Path -LiteralPath $LanRelayAckPath) {
    foreach ($ackLine in Get-Content -LiteralPath $LanRelayAckPath -ErrorAction SilentlyContinue) {
        if ([string]::IsNullOrWhiteSpace($ackLine)) { continue }
        try {
            $ack = $ackLine | ConvertFrom-Json -ErrorAction Stop
            if ($ack.batch_id) { [void]$LanRelayAcked.Add([string]$ack.batch_id) }
        } catch { Write-Warning "Ignoring malformed iPerf3 spool acknowledgement line." }
    }
}
if (Test-Path -LiteralPath $LanRelaySpoolPath) {
    foreach ($spoolLine in Get-Content -LiteralPath $LanRelaySpoolPath -ErrorAction SilentlyContinue) {
        if ([string]::IsNullOrWhiteSpace($spoolLine)) { continue }
        try {
            $entry = $spoolLine | ConvertFrom-Json -ErrorAction Stop
            $batchId = [string]$entry.measurement.batch_id
            if ($batchId -and -not $LanRelayAcked.Contains($batchId)) { $LanRelayQueue.Enqueue($entry) }
        } catch { Write-Warning "Ignoring malformed iPerf3 durable-spool line." }
    }
}

$LanSampleSpoolPath = Join-Path $LanRelaySpoolRoot "participant-samples-pending.jsonl"
$LanSampleAckPath = Join-Path $LanRelaySpoolRoot "participant-samples-acknowledged.jsonl"
$LanSampleAcked = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
$LanSampleQueue = [System.Collections.Generic.Queue[object]]::new()
if (Test-Path -LiteralPath $LanSampleAckPath) {
    foreach ($ackLine in Get-Content -LiteralPath $LanSampleAckPath -ErrorAction SilentlyContinue) {
        if ([string]::IsNullOrWhiteSpace($ackLine)) { continue }
        try {
            $ack = $ackLine | ConvertFrom-Json -ErrorAction Stop
            if ($ack.agent_sample_id) { [void]$LanSampleAcked.Add([string]$ack.agent_sample_id) }
        } catch { Write-Warning "Ignoring malformed sample acknowledgement line." }
    }
}
if (Test-Path -LiteralPath $LanSampleSpoolPath) {
    foreach ($spoolLine in Get-Content -LiteralPath $LanSampleSpoolPath -ErrorAction SilentlyContinue) {
        if ([string]::IsNullOrWhiteSpace($spoolLine)) { continue }
        try {
            $entry = $spoolLine | ConvertFrom-Json -ErrorAction Stop
            $sampleId = [string]$entry.sample.agent_sample_id
            if ($sampleId -and [string]$entry.session_id -eq [string]$PairResult.session_id -and
                -not $LanSampleAcked.Contains($sampleId)) { $LanSampleQueue.Enqueue($entry.sample) }
        } catch { Write-Warning "Ignoring malformed participant sample spool line." }
    }
}

function Write-LanRelaySpool([object]$Entry) {
    $line = ConvertTo-Json -InputObject $Entry -Depth 20 -Compress
    $bytes = [System.Text.UTF8Encoding]::new($false).GetBytes($line + [Environment]::NewLine)
    $stream = [System.IO.File]::Open($LanRelaySpoolPath, [System.IO.FileMode]::Append,
        [System.IO.FileAccess]::Write, [System.IO.FileShare]::Read)
    try {
        $stream.Write($bytes, 0, $bytes.Length)
        $stream.Flush($true)
    } finally { $stream.Dispose() }
}

function Write-LanRelayAcknowledgements([string[]]$BatchIds) {
    if (-not $BatchIds -or $BatchIds.Count -eq 0) { return }
    $stream = [System.IO.File]::Open($LanRelayAckPath, [System.IO.FileMode]::Append,
        [System.IO.FileAccess]::Write, [System.IO.FileShare]::Read)
    try {
        foreach ($batchId in ($BatchIds | Select-Object -Unique)) {
            $line = ConvertTo-Json -InputObject ([ordered]@{
                batch_id = $batchId
                acknowledged_at_utc = [DateTimeOffset]::UtcNow.ToString("o")
            }) -Compress
            $bytes = [System.Text.UTF8Encoding]::new($false).GetBytes($line + [Environment]::NewLine)
            $stream.Write($bytes, 0, $bytes.Length)
            [void]$LanRelayAcked.Add($batchId)
        }
        $stream.Flush($true)
    } finally { $stream.Dispose() }
}

function Write-LanSampleSpool([object]$Sample) {
    $entry = [ordered]@{ session_id = [string]$PairResult.session_id; spooled_at_utc = [DateTimeOffset]::UtcNow.ToString("o"); sample = $Sample }
    $line = ConvertTo-Json -InputObject $entry -Depth 20 -Compress
    $bytes = [System.Text.UTF8Encoding]::new($false).GetBytes($line + [Environment]::NewLine)
    $stream = [System.IO.File]::Open($LanSampleSpoolPath, [System.IO.FileMode]::Append, [System.IO.FileAccess]::Write, [System.IO.FileShare]::Read)
    try { $stream.Write($bytes, 0, $bytes.Length); $stream.Flush($true) } finally { $stream.Dispose() }
}
function Write-LanSampleAcknowledgement([string]$SampleId) {
    if ([string]::IsNullOrWhiteSpace($SampleId)) { throw "Backend acknowledgement omitted agent_sample_id." }
    $line = ConvertTo-Json -InputObject ([ordered]@{ agent_sample_id = $SampleId; acknowledged_at_utc = [DateTimeOffset]::UtcNow.ToString("o") }) -Compress
    $bytes = [System.Text.UTF8Encoding]::new($false).GetBytes($line + [Environment]::NewLine)
    $stream = [System.IO.File]::Open($LanSampleAckPath, [System.IO.FileMode]::Append, [System.IO.FileAccess]::Write, [System.IO.FileShare]::Read)
    try { $stream.Write($bytes, 0, $bytes.Length); $stream.Flush($true) } finally { $stream.Dispose() }
    [void]$LanSampleAcked.Add($SampleId)
}

function Send-LanRelayHttpResponse([System.Net.Sockets.NetworkStream]$Stream, [int]$StatusCode, [string]$Reason, [string]$Body) {
    $bodyBytes = [System.Text.Encoding]::UTF8.GetBytes($Body)
    $crlf = [string][char]13 + [string][char]10
    $header = "HTTP/1.1 $StatusCode $Reason" + $crlf + "Content-Type: application/json; charset=utf-8" + $crlf + "Content-Length: $($bodyBytes.Length)" + $crlf + "Connection: close" + $crlf + "Cache-Control: no-store" + $crlf + $crlf
    $headerBytes = [System.Text.Encoding]::ASCII.GetBytes($header)
    $Stream.Write($headerBytes, 0, $headerBytes.Length)
    if ($bodyBytes.Length -gt 0) { $Stream.Write($bodyBytes, 0, $bodyBytes.Length) }
    $Stream.Flush()
}

function Invoke-LanRelayTcpClient([System.Net.Sockets.TcpClient]$Client) {
    $stream = $Client.GetStream()
    $stream.ReadTimeout = 15000
    $stream.WriteTimeout = 15000
    $status = 400
    $reason = "Bad Request"
    $responseBody = '{"accepted":false}'
    $received = New-Object System.IO.MemoryStream
    try {
        $remoteAddress = $Client.Client.RemoteEndPoint.Address.ToString()
        if ($remoteAddress -ne $LanRelayAllowedPeer) { $status = 403; $reason = "Forbidden"; throw "Peer is not the authorized HP Ethernet address." }
        $buffer = New-Object byte[] 4096
        $headerEnd = -1
        while ($headerEnd -lt 0) {
            $read = $stream.Read($buffer, 0, $buffer.Length)
            if ($read -le 0) { throw "Connection closed before HTTP headers were complete." }
            $received.Write($buffer, 0, $read)
            if ($received.Length -gt 8192) { $status = 431; $reason = "Request Header Fields Too Large"; throw "HTTP headers exceed 8192 bytes." }
            $all = $received.ToArray()
            for ($i = [math]::Max(0, $all.Length - $read - 3); $i -le $all.Length - 4; $i++) {
                if ($all[$i] -eq 13 -and $all[$i+1] -eq 10 -and $all[$i+2] -eq 13 -and $all[$i+3] -eq 10) { $headerEnd = $i + 4; break }
            }
        }
        $all = $received.ToArray()
        $headerText = [System.Text.Encoding]::ASCII.GetString($all, 0, $headerEnd)
        $headerLines = $headerText.TrimEnd([char]13, [char]10) -split ([string][char]13 + [string][char]10)
        if ($headerLines.Count -lt 1 -or $headerLines[0] -notmatch '^POST /iperf3 HTTP/1\.[01]$') { $status = 404; $reason = "Not Found"; throw "Only POST /iperf3 is supported." }
        $headersIn = @{}
        for ($i = 1; $i -lt $headerLines.Count; $i++) {
            if ($headerLines[$i] -match '^([^:]+):\s*(.*)$') { $headersIn[$Matches[1].ToLowerInvariant()] = $Matches[2].Trim() }
        }
        if (-not $headersIn.ContainsKey("content-length")) { throw "Content-Length is required." }
        if ($headersIn.ContainsKey("transfer-encoding")) { throw "Transfer-Encoding is not supported." }
        $contentLength = 0
        if (-not [int]::TryParse([string]$headersIn["content-length"], [ref]$contentLength) -or $contentLength -lt 0) { throw "Invalid Content-Length." }
        if ($contentLength -gt 262144) { $status = 413; $reason = "Payload Too Large"; throw "Request body exceeds 262144 bytes." }
        $bodyOffset = $all.Length - $headerEnd
        $bodyBuffer = New-Object byte[] $contentLength
        $copyCount = [math]::Min($bodyOffset, $contentLength)
        if ($copyCount -gt 0) { [Array]::Copy($all, $headerEnd, $bodyBuffer, 0, $copyCount) }
        $bodyRead = $copyCount
        while ($bodyRead -lt $contentLength) {
            $read = $stream.Read($bodyBuffer, $bodyRead, $contentLength - $bodyRead)
            if ($read -le 0) { throw "Connection closed before the HTTP body was complete." }
            $bodyRead += $read
        }
        $utf8 = New-Object System.Text.UTF8Encoding($false, $true)
        $incoming = $utf8.GetString($bodyBuffer) | ConvertFrom-Json -ErrorAction Stop
        if ($incoming.schema_version -ne 1 -or $incoming.source -ne "hp_windows_iperf3_client" -or $incoming.client.bind_ip -ne $LanRelayAllowedPeer -or $incoming.server.bind_ip -ne $LanRelayBindAddress) {
            $status = 422; $reason = "Unprocessable Entity"; throw "Relay payload did not match expected schema or endpoints."
        }
        $relayEntry = [ordered]@{
            source = "hp_windows_iperf3_client"
            received_by_asus_at_utc = [DateTimeOffset]::UtcNow.ToString("o")
            remote_peer_ip = $remoteAddress
            measurement = $incoming
        }
        # Persist before acknowledging HP. If disk persistence fails, return 500
        # and let the HP controller retry instead of losing a 202-accepted batch.
        $status = 500; $reason = "Internal Server Error"
        Write-LanRelaySpool $relayEntry
        $LanRelayQueue.Enqueue($relayEntry)
        $status = 202; $reason = "Accepted"; $responseBody = '{"accepted":true,"durable":true}'
    } catch {
        if ($status -eq 400) { Write-Warning "Rejected HP iPerf3 relay request: $($_.Exception.Message)" }
    } finally {
        try { Send-LanRelayHttpResponse $stream $status $reason $responseBody } catch {}
        try { $received.Dispose() } catch {}
        try { $Client.Close() } catch {}
    }
}

try {
    $bindIp = [System.Net.IPAddress]::Parse($LanRelayBindAddress)
    $LanRelayListener = [System.Net.Sockets.TcpListener]::new($bindIp, $LanRelayPort)
    $LanRelayListener.Start(16)
    $LanRelayPending = $LanRelayListener.AcceptTcpClientAsync()
    Write-Host ("TCP-based HTTP relay listening only on {0}:{1} (allowed HP peer: {2})." -f $LanRelayBindAddress, $LanRelayPort, $LanRelayAllowedPeer)
} catch {
    if ($LanRelayListener) { try { $LanRelayListener.Stop() } catch {} }
    $LanRelayListener = $null
    try { if ($IperfServerProcess -and -not $IperfServerProcess.HasExited) { Stop-Process -Id $IperfServerProcess.Id -Force } } catch {}
    throw ("Direct-Ethernet TCP relay could not bind to {0}:{1}. {2}" -f $LanRelayBindAddress, $LanRelayPort, $_.Exception.Message)
}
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

# Arm HP only after ASUS listeners and startup measurements are ready.
# remaining_seconds_exact is generated by the backend and avoids relying on HP wall-clock accuracy.
try {
    $ArmSessionControl = Invoke-RestMethod -Uri "$BaseUrl/api/participant/network-agent/session-control" `
        -Method Get -Headers $Headers -TimeoutSec 10
    if ($ArmSessionControl.session_status -ne "active" -or
        [double]$ArmSessionControl.remaining_seconds_exact -le 0) {
        throw "The backend participant experiment session is no longer active."
    }
} catch {
    if ($LanRelayListener) { try { $LanRelayListener.Stop() } catch {} }
    try { if ($IperfServerProcess -and -not $IperfServerProcess.HasExited) { Stop-Process -Id $IperfServerProcess.Id -Force } } catch {}
    throw "Could not confirm the backend session deadline before arming HP. $($_.Exception.Message)"
}
$ControllerStartBody = @{
    session_id = [string]$PairResult.session_id
    started_at = [string]$PairResult.started_at
    expires_at = [string]$PairResult.expires_at
    remaining_seconds_exact = [double]$ArmSessionControl.remaining_seconds_exact
} | ConvertTo-Json -Compress
try {
    $null = Invoke-RestMethod -Uri "$ControllerUrl/experiment/start" `
        -Method Post -ContentType "application/json" -Body $ControllerStartBody -TimeoutSec 75
    $ControllerSessionStarted = $true
    Write-Host "HP controller armed for this participant session; deadline is inherited from the backend."
} catch {
    if ($LanRelayListener) { try { $LanRelayListener.Stop() } catch {} }
    try { if ($IperfServerProcess -and -not $IperfServerProcess.HasExited) { Stop-Process -Id $IperfServerProcess.Id -Force } } catch {}
    throw "Could not arm the HP SoftPerfect session manager. Start the HP controller first and verify direct Ethernet connectivity. $($_.Exception.Message)"
}

Write-Host "Paired with the participant experiment session."
Write-Host "Collecting adapter counters only from ASUS direct Ethernet $LanRelayBindAddress. Wi-Fi and virtual adapters are excluded."
Write-Host ("Baseline active tests: " + ($StartupTests | ConvertTo-Json -Depth 8 -Compress))
Write-Host "Sampling adapter statistics every $IntervalSeconds seconds and running five-packet ICMP bursts every 30 seconds. Press Ctrl+C to stop."

$SampleCount = 0
$SampleUploadGenerated = 0
$SampleUploadRetryAttempts = 0
$LastPingAtMonoMs = [System.Diagnostics.Stopwatch]::GetTimestamp() * 1000.0 / [System.Diagnostics.Stopwatch]::Frequency
$LatestPing = $StartupTests.icmp_burst
$FinalTests = $null
$FinalTestsCompleted = $false
$FinalTestsUploaded = $false

try {
while ([DateTime]::UtcNow -lt $ExpiresAt) {
    $now = [DateTimeOffset]::UtcNow
    $nowMonoMs = [System.Diagnostics.Stopwatch]::GetTimestamp() * 1000.0 / [System.Diagnostics.Stopwatch]::Frequency
    $remainingSeconds = ($ExpiresAt - [DateTime]::UtcNow).TotalSeconds

    # The backend is authoritative for early task completion and session invalidation.
    try {
        $SessionControl = Invoke-RestMethod -Uri "$BaseUrl/api/participant/network-agent/session-control" `
            -Method Get -Headers $Headers -TimeoutSec 15
        if ($SessionControl.session_status -ne "active") {
            $StopOutcome = if ([DateTime]::UtcNow -ge $ExpiresAt) { "time_expired" } else { "session_invalidated" }
            break
        }
        if ($SessionControl.all_assigned_tasks_completed -and [int]$SessionControl.assignments_total -gt 0) {
            if (-not $FinalTestsCompleted) {
                $FinalTests = Get-ActiveNetworkTests $PingHost $PairResult "early_completion"
                $LatestPing = $FinalTests.icmp_burst
                $LastPingAtMonoMs = [System.Diagnostics.Stopwatch]::GetTimestamp() * 1000.0 / [System.Diagnostics.Stopwatch]::Frequency
                $FinalTestsCompleted = $true
            }
            $StopOutcome = "completed"
            if (-not $FinalIperf3Requested) {
                if ($null -eq $FinalIperf3RequestAt) { $FinalIperf3RequestAt = [DateTime]::UtcNow }
                $FinalIperf3Requested = Invoke-ControllerFinalize `
                    ([double]$SessionControl.remaining_seconds_exact) `
                    ([int]$SessionControl.assignments_total) `
                    ([int]$SessionControl.assignments_completed) `
                    ([string]$SessionControl.all_assigned_tasks_completed_at)
            }
        }
    } catch {
        $controlStatus = $null
        try { $controlStatus = [int]$_.Exception.Response.StatusCode } catch {}
        if ($controlStatus -in @(401, 403, 410)) {
            $StopOutcome = if ([DateTime]::UtcNow -ge $ExpiresAt) { "time_expired" } else { "session_invalidated" }
            break
        }
        Write-Warning "Session-control check failed; collection continues until the authoritative deadline: $($_.Exception.Message)"
    }

    try {
        $ControllerState = Invoke-RestMethod -Uri "$ControllerUrl/experiment/status" -Method Get -TimeoutSec 5
        $finalIperfState = $ControllerState.iperf3_final
        if ($StopOutcome -eq "completed" -and $FinalIperf3Requested -and
            $null -ne $finalIperfState -and $finalIperfState -isnot [string] -and
            $finalIperfState.available -eq $false) {
            $FinalIperf3Uploaded = $true
        }
        if (-not $ControllerState.active) {
            if ($ControllerState.outcome -eq "completed") {
                $StopOutcome = "completed"
                # Still upload the final sample/queued iPerf3 result before exiting.
            } else {
                if ($ControllerState.outcome -eq "time_expired") { $StopOutcome = "time_expired" }
                elseif ($ControllerState.outcome -eq "session_invalidated") { $StopOutcome = "session_invalidated" }
                else { $StopOutcome = "agent_stopped" }
                break
            }
        }
    } catch {
        Write-Warning "HP controller status check failed: $($_.Exception.Message)"
    }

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
    # Accept completed TCP relay requests without blocking the 5-second sampler.
    if ($null -ne $LanRelayListener -and $null -ne $LanRelayPending -and $LanRelayPending.IsCompleted) {
        $client = $null
        try {
            $client = $LanRelayPending.GetAwaiter().GetResult()
            Invoke-LanRelayTcpClient $client
        } catch {
            if ($client) { try { $client.Close() } catch {} }
            Write-Warning "Physical-LAN TCP relay request failed: $($_.Exception.Message)"
        } finally {
            if ($LanRelayListener) {
                try { $LanRelayPending = $LanRelayListener.AcceptTcpClientAsync() } catch { $LanRelayPending = $null }
            }
        }
    }

    $LanIperf3Batch = @()
    # Bound each API request while allowing queued batches to drain after recovery.
    while ($LanRelayQueue.Count -gt 0 -and $LanIperf3Batch.Count -lt 6) {
        $LanIperf3Batch += $LanRelayQueue.Dequeue()
    }
    $ContainsFinalIperf3 = $false
    foreach ($entry in $LanIperf3Batch) {
        $measurementPhase = [string]$entry.measurement.measurement.phase
        if ($measurementPhase -in @("early_completion", "near_deadline")) {
            $ContainsFinalIperf3 = $true
        }
    }

    $now = [DateTimeOffset]::UtcNow
    $nowMonoMs = [System.Diagnostics.Stopwatch]::GetTimestamp() * 1000.0 / [System.Diagnostics.Stopwatch]::Frequency
    $Sample = [ordered]@{
        agent_sample_id = [guid]::NewGuid().ToString("D")
        agent_session_id = [string]$PairResult.session_id
        agent_version = "1.5.0-direct-ethernet-durable-sample-spool"
        operating_system = [System.Environment]::OSVersion.VersionString
        sampled_at = $now.ToString("o")
        client_monotonic_ms = [math]::Round($nowMonoMs, 3)
        clock_sync = $ClockSync
        sample_interval_seconds = $IntervalSeconds
        interface = (Get-InterfaceSnapshot)
        icmp_burst = $LatestPing
        icmp_burst_age_seconds = [math]::Round((($nowMonoMs - $LastPingAtMonoMs) / 1000.0), 2)
    }
    if ($LanIperf3Batch.Count -gt 0) { $Sample.physical_lan_iperf3_samples = $LanIperf3Batch }
    if ($SampleCount -eq 0) { $Sample.active_tests = $StartupTests }
    if ($FinalTestsCompleted -and $null -ne $FinalTests -and -not $FinalTestsUploaded) { $Sample.active_tests_near_end = $FinalTests }

    # Once task completion and final iPerf3 are acknowledged, stop generating
    # new telemetry and drain the existing durable queue before stopping HP.
    if (-not ($StopOutcome -eq "completed" -and $FinalTestsUploaded -and $FinalIperf3Uploaded)) {
        Write-LanSampleSpool $Sample
        $LanSampleQueue.Enqueue($Sample)
        $SampleUploadGenerated++
    }
    $SampleToUpload = $LanSampleQueue.Peek()
    $Body = @{ sample = $SampleToUpload } | ConvertTo-Json -Depth 20 -Compress
    try {
        $uploadResponse = $null
        $lastUploadError = $null
        for ($uploadAttempt = 1; $uploadAttempt -le 3; $uploadAttempt++) {
            try {
                $uploadResponse = Invoke-RestMethod -Uri "$BaseUrl/api/participant/network-agent/samples" `
                    -Method Post -ContentType "application/json" -Headers $Headers -Body $Body -TimeoutSec 20
                break
            } catch {
                $lastUploadError = $_
                $SampleUploadRetryAttempts++
                $status = $null
                try { $status = [int]$_.Exception.Response.StatusCode } catch {}
                if ($status -in @(401, 403, 410)) { throw }
                if ($uploadAttempt -lt 3) { Start-Sleep -Seconds $uploadAttempt }
            }
        }
        if ($null -eq $uploadResponse) { throw "Sample upload remained unacknowledged after three attempts: $($lastUploadError.Exception.Message)" }
        if ($uploadResponse.accepted -ne $true -or [string]$uploadResponse.agent_sample_id -ne [string]$SampleToUpload.agent_sample_id) {
            throw "Backend did not acknowledge the exact participant sample ID."
        }
        $expectedBatchIds = @($SampleToUpload.physical_lan_iperf3_samples | ForEach-Object {
            if ($_.measurement -and $_.measurement.batch_id) { [string]$_.measurement.batch_id }
        } | Where-Object { $_ } | Select-Object -Unique)
        if ($expectedBatchIds.Count -gt 0) {
            $persistedBatchIds = @($uploadResponse.physical_lan_iperf3_batch_ids | ForEach-Object { [string]$_ })
            $missingBatchIds = @($expectedBatchIds | Where-Object { $_ -notin $persistedBatchIds })
            if ($uploadResponse.physical_lan_iperf3_persistence_verified -ne $true -or $missingBatchIds.Count -gt 0) {
                throw "Backend did not confirm durable persistence for every physical iPerf3 batch. Pending batch count: $($missingBatchIds.Count)."
            }
            Write-LanRelayAcknowledgements $expectedBatchIds
        }
        Write-LanSampleAcknowledgement ([string]$SampleToUpload.agent_sample_id)
        $null = $LanSampleQueue.Dequeue()
        $SampleCount++
        $Primary = $SampleToUpload.interface.primary_interface
        $Name = if ($Primary) { $Primary.name } else { "adapter unknown" }
        $Type = if ($Primary) { $Primary.interface_type } else { "unknown" }
        $Speed = if ($Primary -and $null -ne $Primary.link_speed_mbps) { $Primary.link_speed_mbps } else { "N/A" }
        Write-Host "Samples acknowledged $SampleCount | pending $($LanSampleQueue.Count) | $Name | $Type | link $Speed Mbps | scope direct Ethernet only"
        if ($null -ne $SampleToUpload.active_tests_near_end) { $FinalTestsUploaded = $true }
        $ContainsFinalIperf3 = $false
        foreach ($entry in @($SampleToUpload.physical_lan_iperf3_samples)) {
            $measurementPhase = [string]$entry.measurement.measurement.phase
            if ($measurementPhase -in @("early_completion", "near_deadline")) { $ContainsFinalIperf3 = $true }
        }
        if ($ContainsFinalIperf3) { $FinalIperf3Uploaded = $true }
        if ($StopOutcome -eq "completed") {
            if ($FinalIperf3Uploaded -and $LanSampleQueue.Count -eq 0) {
                $ControllerStopSent = Invoke-ControllerStop "completed"
                if (-not $ControllerStopSent) {
                    Write-Warning "All assigned tasks are complete, but HP has not confirmed SoftPerfect idle. Its independent deadline supervisor remains armed."
                }
                break
            } elseif ($LanSampleQueue.Count -eq 0 -and $FinalIperf3RequestAt -and
                ([DateTime]::UtcNow - $FinalIperf3RequestAt).TotalSeconds -ge 45) {
                Write-Warning "Final HP iPerf3 result was not relayed within 45 seconds; stopping the completed session."
                $ControllerStopSent = Invoke-ControllerStop "completed"
                break
            }
        }
    } catch {
        $status = $null
        try { $status = [int]$_.Exception.Response.StatusCode } catch {}
        if ($status -in @(401, 403, 410)) {
            Write-Host "Agent stopped: participant token expired, session ended or consent is no longer active."
            break
        }
        Write-Warning "Sample upload failed: $($_.Exception.Message)"
        # The complete sample and attached iPerf3 batches remain in the durable sample spool/queue.
    }
    if ([DateTime]::UtcNow -ge $ExpiresAt) { break }
    Start-Sleep -Seconds $IntervalSeconds
}

} finally {
    if ($ControllerSessionStarted -and -not $ControllerStopSent) {
        if (-not $StopOutcome) {
            $StopOutcome = if ([DateTime]::UtcNow -ge $ExpiresAt) { "time_expired" } else { "agent_stopped" }
        }
        $ControllerStopSent = Invoke-ControllerStop $StopOutcome
        if (-not $ControllerStopSent) {
            Write-Warning "HP controller stop was not confirmed. The controller's independent deadline supervisor remains the safety fallback."
        }
    }
    if ($LanRelayListener) { try { $LanRelayListener.Stop() } catch {} }
    if ($IperfServerProcess -and -not $IperfServerProcess.HasExited) {
        try { Stop-Process -Id $IperfServerProcess.Id -Force -ErrorAction SilentlyContinue } catch {}
    }
}
Write-Host "Agent finished. Samples acknowledged: $SampleCount | generated: $SampleUploadGenerated | pending: $($LanSampleQueue.Count) | retry attempts: $SampleUploadRetryAttempts"

