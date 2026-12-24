# LLM-QoE-Lab — Windows two-laptop experiment tools

This folder centralizes the Windows controller, SoftPerfect profiles, ASUS participant agent launchers, and logs inside the project. The API and web application remain under `production/`.

## Fixed experimental path

- HP OMEN physical Ethernet: `192.168.50.2`, MAC `F0-4E-A4-2B-FF-9D`
- ASUS TUF physical Ethernet: `192.168.50.1`
- SoftPerfect adapter index: `3` (SoftPerfect's own adapter index; not Windows InterfaceIndex)
- SoftPerfect rule: outbound IPv4 to `192.168.50.1` on adapter `3`
- ASUS iPerf3 server: `192.168.50.1:5201`
- ASUS measurement relay: `192.168.50.1:5202`
- HP controller: `192.168.50.2:8091`
- HP API: `192.168.50.2:8088`
- Wi-Fi, Tailscale, Docker bridges and virtual adapters are excluded from experimental traffic and adapter measurements.

## What the session manager does

1. The backend creates the authoritative 600-second participant experiment session.
2. The five-minute pairing-code expiry is used only for pairing. It is not the experiment deadline.
3. After ASUS iPerf3 and relay listeners are ready, the participant agent sends the backend's exact session start and expiry timestamps to the HP controller.
4. The HP controller runs a background supervisor. SoftPerfect trial runs are requested for 55 seconds. When SoftPerfect reports `stopped_by=duration`, the supervisor starts the same selected profile again on the same verified physical adapter.
5. Profile changes from the API are accepted only while the participant session manager is active.
6. The ASUS agent polls the authenticated backend session-control endpoint. When every assignment for the participant and experiment is `completed`, it uploads a final network sample and asks HP to stop.
7. The HP controller runs the final iPerf3 batch, stops SoftPerfect and verifies `state=idle`.
8. If the participant session reaches its backend deadline, the controller independently stops SoftPerfect even if the ASUS agent or API connection disappears. The result is recorded as `time_expired`, not `completed`.
9. Consent/session invalidation and manual stop are separate outcomes. Token expiry is not recorded as successful completion.

## iPerf3 measurement plan

The HP controller discovers `iperf3.exe` from PATH and binds the client to `192.168.50.2`. It sends three JSON measurements to the ASUS relay:

- TCP upload: HP to ASUS (subject to the configured HP egress impairment).
- TCP reverse/download: ASUS to HP (reverse direction; not subject to the HP-to-ASUS egress rule).
- UDP: HP to ASUS at 1 Mbps (subject to the configured HP egress impairment).

A batch runs at session start and near the deadline. On early task completion, the agent requests a final batch while sufficient time remains; if fewer than about 40 seconds remain and no final batch is already running, it is skipped so the 10-minute cutoff is not exceeded. The tests are bounded (three seconds per test, with an eight-second process timeout); they are not continuous background traffic.

## Installation

1. Extract the supplied patch archive into the root of this existing repository, preserving its `production/` folder structure.
2. Run PowerShell as Administrator from the project root:

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\production\experiment-tools\scripts\APPLY-SESSION-MANAGER-PATCH.ps1
```

On HP, the installer backs up every file it changes under `production\backups\session-manager-patch-*`, applies the backend/agent/UI patch, rebuilds only the `api` and `web` services in the existing `llm-qoe-hp` Compose project, and runs Python syntax checks. It moves the one-time patch payload into that ignored backup folder after success so duplicate copies of `main.py` and the agent do not remain in the active project. It does not delete existing files or alter `.env.production`.

On ASUS, if you are applying the patch before pulling the updated GitHub repository, extract the same archive and run:

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\INSTALL-ASUS-AGENT.ps1
```

This installs only the participant agent and makes a local backup; it does not touch Docker or the backend.

`C:\ProgramData\LLM-QoE-Windows-Controller\controller.env` remains outside Git and is read by the HP launcher. Its `QOE_WINDOWS_AGENT_TOKEN` must match the value in `production\.env.production`; the launcher checks this without printing either value.

## Start the experiment

### HP OMEN — first

Run PowerShell as Administrator:

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\START-HP-EXPERIMENT.ps1
```

The launcher verifies the physical adapter, checks iPerf3, starts the existing `llm-qoe-hp` Docker Compose project only if the API is not healthy, and starts the project-local Windows controller. It does not start a second Docker project if the API is already healthy.

### ASUS TUF — second

Run PowerShell as Administrator:

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\START-ASUS-PARTICIPANT.ps1
```

Enter the one-time pairing code from the participant page. Keep the window open. The script configures the ASUS URL reservation/firewall for the physical-LAN relay, verifies the direct Ethernet route, and starts the participant agent.

### Stop manually

On HP:

```powershell
.\STOP-EXPERIMENT.ps1
```

This requests a manual stop and verifies that SoftPerfect is idle. The ASUS agent detects the controller stop and closes its iPerf3 server and relay.

### Roll back the patch

If a validation fails:

```powershell
.\production\experiment-tools\scripts\ROLLBACK-SESSION-MANAGER-PATCH.ps1
```

This restores the backend, participant agent, participant UI and downloadable agent package from the installer's timestamped backup.

## Status and logs

- Controller status: `http://127.0.0.1:8091/status` (Bearer token required)
- API health: `http://127.0.0.1:8088/health/ready`
- Controller stdout/stderr: `production\experiment-tools\logs\`
- ASUS iPerf3 logs: `%TEMP%\llm-qoe-asus-iperf3-server-5201*.log`

The controller status response includes the session deadline, completion outcome, SoftPerfect restart count, and initial/final iPerf3 delivery status.

## Project cleanup audit

See `PROJECT-CLEANUP-AUDIT.md` for the reviewed keep/remove/archive classification. The patch does not delete legacy snapshots or backup folders.

## Safety notes

- Do not change the configured physical adapter, MAC, IP addresses, profile interface index, or destination.
- Do not use Wi-Fi, Tailscale, WSL or Docker bridges for experiment traffic.
- Do not commit `controller.env`, `.env.production`, `.env.qa`, database dumps, logs, or local credentials.
- Keep the original backup files until a complete test run confirms early completion, deadline expiry, automatic trial restart, iPerf3 delivery and final engine-idle verification.
