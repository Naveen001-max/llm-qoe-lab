# Windows participant network measurement agent

This is a PowerShell agent for a participant's own Windows computer. It pairs to one participant experiment session and uploads measurements to the research platform over HTTPS.

## Measurements

- Every 5 seconds: active physical network adapters, default-route adapter, adapter link speed, cumulative sent/received bytes and packets, byte-counter-derived RX/TX traffic rates, interface errors and drops.
- Wi-Fi when Windows exposes it: signal percentage, channel, radio type, frequency band, receive PHY rate and transmit PHY rate. SSID, BSSID, MAC addresses, local IP addresses, browsing history, prompts and packet contents are not collected.
- Every 30 seconds: a five-packet ICMP burst to the research platform host. The sample contains mean/min/max RTT, RTT standard deviation, mean absolute consecutive RTT delta and ICMP probe loss. ICMP loss may reflect firewall/host filtering; it is not automatically application packet loss. The RTT-delta statistic is not UDP jitter.
- At session start and near session end, if a dedicated participant-reachable iPerf3 server is configured and `iperf3.exe` is installed: three-second TCP upload, TCP download (reverse mode) and UDP measurements. UDP results include iPerf3 jitter, packet loss and throughput. These tests are not continuously run during LLM interaction.

## Interpretation

- Adapter link speed is the negotiated local link rate, not internet bandwidth.
- RX/TX traffic rates are observed interface traffic, not available capacity.
- TCP upload/download throughput is achieved throughput to the configured iPerf3 target.
- ICMP RTT and RTT variation are ICMP path measurements.
- UDP jitter and loss are only populated by the iPerf3 UDP test.
- The agent never claims a missing measurement is zero. If iPerf3 is not configured or installed, the payload records an explicit unavailable reason.

## Run

The participant must have a current one-time pairing code from the experiment page. Extract the downloaded ZIP, open PowerShell in the extracted directory, and run:

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\run_agent.ps1 -Server "https://YOUR-RESEARCH-PLATFORM-DOMAIN"
```

Enter the one-time code when prompted. Keep the PowerShell window running for the 10-minute experiment session. The agent stops when the session token expires or the participant presses Ctrl+C.

The agent requires Windows PowerShell 5.1 or PowerShell 7 with the built-in NetTCPIP/NetAdapter cmdlets. No Python installation or third-party PowerShell module is required. Active iPerf3 measurements additionally require `iperf3.exe` on PATH and a participant-reachable iPerf3 server.
