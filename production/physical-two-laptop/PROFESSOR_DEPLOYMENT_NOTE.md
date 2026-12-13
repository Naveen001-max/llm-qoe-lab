# LLM QoE Lab — Two-Page Deployment and Traffic-Flow Note

## Page 1 — Deployment architecture

The experiment uses two physical laptops and one upstream Wi-Fi router. The admin laptop boots native Ubuntu Linux. Its physical Wi-Fi adapter is the WAN interface connected to the router; its physical Ethernet adapter is the isolated experiment LAN interface. The participant laptop runs Windows 11 and connects by Ethernet directly to the admin laptop. The participant's Wi-Fi is disconnected during controlled trials to prevent route bypass.

The admin laptop performs IPv4 forwarding and NAT from the participant Ethernet subnet to its Wi-Fi WAN. Linux `tc/netem` applies configured delay, jitter, loss and rate limitation to the physical WAN egress. WAN ingress is redirected to an IFB device and shaped in the reverse direction. The LAN interface is not separately shaped, avoiding duplicate impairment. The privileged gateway agent is installed as a native Ubuntu systemd service, not inside Docker or WSL2.

The LLM QoE Lab web application/API is hosted remotely so the participant's browser connects to a cloud endpoint through the physical gateway. A Vercel deployment may serve the React frontend, but the FastAPI backend, persistent database and cache require separate hosting. The gateway's control API is reached through a private authenticated tunnel; the privileged `/profile` endpoint is not exposed directly to the public Internet. The admin uses the same admin dashboard to create experiments, assign tasks, set network profiles, monitor telemetry and export records. The participant uses the participant chat/task interface and the Windows measurement agent.

**Deployment acceptance condition:** the platform URL used by the participant must resolve to the remote deployment; Windows must select the admin laptop as its Ethernet default gateway; packet capture must show participant HTTPS traffic on the admin laptop's Wi-Fi WAN; and the Linux qdisc profile must be present on WAN and IFB. Until all four are demonstrated, the topology is configured but not physically verified.

## Page 2 — Traffic flows, synchronisation and datasets

### Traffic flows

1. **Participant request:** Windows browser → physical Ethernet → admin Ubuntu LAN NIC → Linux forwarding/NAT → admin Ubuntu Wi-Fi NIC → router/Internet → cloud FastAPI service.
2. **LLM response:** cloud FastAPI service → Internet/router → admin Ubuntu Wi-Fi NIC → IFB ingress shaping → admin Ubuntu LAN NIC → participant Ethernet → Windows browser. The API streams provider output to the participant using the existing streaming protocol.
3. **LLM provider flow:** cloud FastAPI service → Groq/Gemini provider API → cloud FastAPI service. The participant-facing stream then returns through the physical gateway. Provider-side inference timing is recorded only when the provider exposes it; client-observed stream timing is labelled separately.
4. **Admin control flow:** admin dashboard → cloud API → private authenticated tunnel → local Ubuntu gateway agent → `tc/netem`. Profile application and live qdisc verification are recorded as control-plane events, not as participant packet measurements.
5. **Measurement flow:** Windows agent posts timestamped adapter/probe/iPerf3 samples to the cloud API. The gateway agent supplies qdisc snapshots/counters. Browser/API telemetry supplies TTFT, stream event gaps, response bytes/chunks and duration. Records are joined using experiment, participant, task, trace and request identifiers where available.

### Synchronisation

All systems use UTC timestamps. Ubuntu gateway and cloud services use NTP/chrony; Windows records UTC timestamps and clock-offset/synchronisation observations where supported. Cross-host one-way delay is not calculated unless clock offset and uncertainty are measured and within a declared tolerance. Monotonic clocks are used for local elapsed-time measurements. The dataset retains raw timestamps and synchronisation metadata rather than silently correcting them.

### Datasets and provenance

- **Participant network CSV:** physical Windows NIC identity/type (without MAC/SSID/BSSID), link rate, byte/packet deltas, RX/TX rates, adapter errors/drops, Wi-Fi diagnostics where available, ICMP RTT/loss and optional iPerf3 TCP throughput/UDP jitter/loss.
- **Gateway qdisc records:** physical WAN and IFB qdisc configuration, snapshots and counter deltas (bytes, packets, drops, overlimits and requeues), with the profile and verification result.
- **LLM request/event records:** provider/model, provider TTFT if exposed, client TTFT, SSE event gaps, response duration, bytes/chunks, token counts and participant QoE rating.
- **Path-verification evidence:** participant route table, gateway interface addresses/counters, WAN packet capture metadata, qdisc verification and timestamps for each run.

Configured impairment values are stored separately from measured outcomes. ICMP RTT variation is not labelled UDP jitter; adapter link rate is not labelled Internet bandwidth; qdisc counters are not per-flow; client stream gaps are not claimed as model-internal token latency. Missing measurements remain null/unavailable. Existing Docker/WSL measurements are retained separately as virtual/local-path diagnostics and are not represented as physical experiment data.
