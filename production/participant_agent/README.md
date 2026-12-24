# Windows participant network agent — direct Ethernet build

This agent is part of the LLM-QoE-Lab two-laptop experiment.

## Fixed topology

- HP OMEN API/controller: `192.168.50.2`
- ASUS TUF physical Ethernet: `192.168.50.1`
- ASUS iPerf3 server: `192.168.50.1:5201`
- ASUS relay: `192.168.50.1:5202`
- HP iPerf3 client binds to `192.168.50.2`
- Wi-Fi, Tailscale, Docker bridges and virtual adapters are not used for experiment traffic.

## Session lifecycle

1. The backend creates the authoritative 10-minute `ParticipantExperimentSession`.
2. The one-time pairing code is valid for five minutes only to complete pairing. It is not the experiment deadline.
3. The paired network-agent JWT expires at the backend session deadline.
4. After the ASUS iPerf3 listener and LAN relay are ready, the agent arms the HP controller using the backend's exact `started_at` and `expires_at`.
5. The agent polls the backend's authenticated session-control endpoint. When every assignment for this participant and experiment is `completed`, it uploads a final sample and requests an early stop.
6. If the backend session expires, consent is invalidated, or the participant agent stops, the agent notifies the HP controller when possible.
7. The HP controller independently enforces the 10-minute deadline, automatically restarts SoftPerfect's 55-second trial sessions, and verifies that the engine is idle after stopping.

## Measurements

- ASUS physical Ethernet adapter counters are sampled every five seconds.
- ICMP bursts are sampled every 30 seconds.
- Clock synchronization uses the backend's authenticated clock endpoint.
- HP runs iPerf3 TCP upload, TCP reverse/download, and UDP tests at session start and near the session end. On early completion, a final batch is requested when enough time remains; it is skipped when fewer than about 40 seconds remain and no batch is already running, so the 10-minute stop is not delayed. Results are relayed to ASUS and uploaded with the next network sample.
- Missing or failed measurements are represented as unavailable; they are not converted to zero.

## Start

On ASUS, run PowerShell as Administrator:

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\production\experiment-tools\scripts\START-ASUS-PARTICIPANT.ps1
```

Enter the one-time pairing code when prompted. Keep the window open until the agent reports that the session has ended.
