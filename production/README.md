# LLM QoE Lab — Production Full-Stack Platform

This repository contains one authoritative application stack. The legacy root dashboard, its separate backend, the proxy-container NetEm implementation and the duplicate static frontend have been removed.

## Architecture

- `app/` — FastAPI backend, PostgreSQL/SQLAlchemy, Redis coordination, authentication, experiment protocol, streaming, telemetry and exports.
- `web/` — React + TypeScript administrator, participant and scorer interfaces.
- `gateway/` — authenticated external Ubuntu Linux gateway agent and `tc/netem` + IFB setup.
- `migrations/` — Alembic schema history.
- `inference/` — optional separate LLM/SLM inference services and model manifests.
- `observability/` — Prometheus and Grafana configuration.
- `protocol/` — controlled tasks, rubrics, questionnaires and dataset dictionary.

## Selected network-emulation architecture

The production platform uses the **external Linux gateway agent**. It does not use an LLM HTTP proxy container. A dedicated Ubuntu gateway routes participant traffic to the application and applies Linux `tc/netem` on its WAN interface; ingress is redirected to `ifb0` for the reverse direction. The FastAPI service controls the agent over authenticated HTTPS.

The agent returns raw `tc -s qdisc show` output and structured per-qdisc counters. The API stores a qdisc snapshot after profile application, reads another snapshot before resetting the profile, calculates per-qdisc deltas for bytes, packets, drops, overlimits and requeues, and records a `network_qdisc_measurement` event joined to the request ID. WAN egress and IFB ingress remain separate. Parent and child qdiscs must not be summed because hierarchical qdiscs can count the same packet at multiple levels.

The React admin Network Controls page displays live qdisc counters when the gateway is reachable. Request CSV, full study JSON, Excel Requests sheet and Event Ledger include request-window qdisc measurements and their snapshots.

**Measurement boundary:** counters are interface/qdisc-wide, not per-flow. The measurement window starts after profile application and ends before baseline reset; it includes a small amount of gateway-control-plane traffic and may include other traffic on the dedicated interface. Do not label qdisc counters as jitter. Use packet capture/inter-arrival analysis for packet-level jitter. HTTPS RTT, ICMP RTT, qdisc counters and throughput are separate measurements.

## Physical topology and deployment

Use the dedicated two-NIC Ubuntu gateway described in [`gateway/README.md`](gateway/README.md). Do not install the privileged gateway on a shared campus or production network without explicit network-owner approval. WSL2 can run the application stack for development, but it is not a dependable physical Linux gateway for shaping the Windows Ethernet adapter. Real physical-path measurements require the external Ubuntu gateway and a separate participant computer whose traffic is verified to traverse it.

## Two-physical-laptop experiment mode

The native physical setup is documented in [`physical-two-laptop/README.md`](physical-two-laptop/README.md), with a two-page professor deployment note at [`physical-two-laptop/PROFESSOR_DEPLOYMENT_NOTE.md`](physical-two-laptop/PROFESSOR_DEPLOYMENT_NOTE.md). In this mode the admin laptop boots native Ubuntu and routes the participant Windows laptop from its physical Ethernet NIC to its physical Wi-Fi WAN NIC. NetEm is applied on the WAN with IFB ingress shaping. Docker/WSL2 interfaces are excluded.

The participant-facing application/API must be hosted remotely for the participant's HTTPS/SSE traffic to traverse this gateway on its way to the cloud platform. Vercel can host the React frontend, but it does not host this persistent FastAPI service or the privileged gateway. The gateway controller must be reachable from the remote API only through a private authenticated tunnel. The physical-path acceptance test requires a participant route through the admin gateway, WAN packet-capture evidence, and live qdisc verification. Until all are demonstrated, mark the path unverified.

## Configure the production application

```bash
cp .env.production.example .env.production
# Edit .env.production locally; do not share it or commit it.
docker compose --env-file .env.production -f docker-compose.yml config --quiet
docker compose --env-file .env.production -f docker-compose.yml up -d --build
docker compose --env-file .env.production -f docker-compose.yml ps
```

The API container runs Alembic migrations before starting. If startup reports a migration conflict, inspect the Alembic revision and PostgreSQL schema; do not delete the PostgreSQL volume. The moral-dilemma migration checks for existing tables and indexes before creating them.

Create the first administrator interactively:

```bash
docker compose --env-file .env.production -f docker-compose.yml exec -it api python -m app.cli create-admin --username admin
```

Open `https://<PUBLIC_DOMAIN>`. Configure model provenance and complete deployment checks before creating an experiment. Formal human-subject randomisation requires genuine institutional ethics approval and participant consent. Synthetic technical checks must not be represented as an approved human study.

## Gateway configuration

- API: `GATEWAY_CONTROL_URL=https://qoe-gateway.lab:8090`
- Agent token: identical high-entropy `GATEWAY_TOKEN` and `QOE_GATEWAY_TOKEN` values
- CA: install the issuing CA certificate at `GATEWAY_CA_BUNDLE` inside the API container
- Gateway: bind the agent to the dedicated gateway host and restrict TCP/8090 to the API host only
- Enforcement: keep `REQUIRE_GATEWAY=true` for real network-condition experiments

The gateway agent is installed as a host systemd service, not as a Docker service. The compose stack contains only the application, database/cache, web ingress and observability components.

## Validation

Run `bash production/run_full_validation.sh` from the repository root. It validates the React build, Compose configuration, database/cache/API readiness, configured provider endpoints and an isolated Linux NetEm namespace. Physical gateway routing and qdisc behavior still require a live external gateway and participant traffic-path verification.

## Security and research integrity

- Keep `.env.production`, inference environment files, TLS private keys and provider tokens outside version control and distributable archives.
- The gateway agent is privileged because it changes host qdiscs. Restrict management access to the API host.
- Keep PostgreSQL, Redis, Prometheus and Grafana private.
- Use encrypted backups and define data-retention/deletion rules.
- The software package is not proof of a physically installed gateway, verified traffic path, ethics approval or validated human-subject study.


## Participant experiment session and Windows network agent

Each participant receives a persistent **10-minute session per experiment**, beginning when they first open a task in that experiment. The timer is shared across that participant's tasks in the same experiment and enforced by the API, not only by the browser. At expiry, new task starts and new AI requests are rejected; a response stream already in progress is allowed to finish.

The Windows participant agent is separate from the Ubuntu gateway agent:

- The Windows agent runs on the participant's own Windows computer.
- It samples active network adapters, link speed, interface byte/packet counters, errors/drops and per-interval traffic-rate estimates.
- Where Windows exposes them, it records Wi-Fi signal percentage, radio type, channel, frequency band and receive/transmit rates.
- It periodically measures ICMP RTT to the public research-platform host.
- It runs one short TCP and one UDP iPerf3 test at agent startup only when a dedicated participant-reachable iPerf3 server is configured.
- It does not collect SSID, BSSID, MAC address, local IP addresses, browsing history or packet contents.

The participant task screen displays a single-use pairing code and a download link for the Windows agent. Pairing codes expire after five minutes; the agent token is scoped to that participant's experiment session and expires with the 10-minute session. The agent posts samples over HTTPS. Samples are joined to the active participant, experiment, assignment, trace and request where available.

### Optional participant-reachable iPerf3 server

Set `PARTICIPANT_NETWORK_IPERF3_HOST`, `PARTICIPANT_NETWORK_IPERF3_PORT` and `PARTICIPANT_NETWORK_IPERF3_UDP_BITRATE` in the local `.env.production` only if a dedicated iPerf3 server is reachable from participant computers. Start that server in `iperf3 -s` mode and allow the configured TCP and UDP port through its firewall. Do not use the internal Compose `iperf3-server` for participant-side tests: it is on the private Docker inference network and measures a different segment.

Without this external server, the agent still captures local adapter and Wi-Fi diagnostics, but active TCP throughput and UDP jitter/loss are reported as unavailable. The Windows agent's startup tests add traffic and are explicitly timestamped; they are not repeated during the experiment.

### Participant workbooks

Admin → Data Exports now lists participant-specific workbook downloads. Each participant workbook contains a Read Me, an Experiment Manifest and exactly one consolidated data sheet per experiment. Each row represents one source record (`record_type` identifies it), while `source_record_json` preserves the complete source record and the common join columns retain experiment, assignment, task, trace and request identifiers. Participant network samples are included in the corresponding experiment sheet. Global Docker-network probes are excluded from participant workbooks because they are not attributable to an individual participant's access connection.
