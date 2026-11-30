# WP1-WP6 implementation — single laptop / WSL2 Ubuntu

This is an overlay for the existing `production` directory. It preserves the existing PostgreSQL/Redis data and uses the inference providers already configured in `.env.production`. No local inference runtime or model downloads are part of this deployment.

## Deployment

Run from the existing production directory:

```powershell
docker compose --env-file .env.production config -q
docker compose --env-file .env.production build api web gateway
docker compose --env-file .env.production up -d --wait --wait-timeout 300 postgres redis iperf3-server gateway api web caddy prometheus grafana
```

Do not run `docker compose down`, reset the database, or delete named data volumes.

## Single-laptop topology

- Windows: participant and administrator browser.
- WSL2 Ubuntu: Linux measurement utilities.
- Docker gateway container: virtual multi-homed network namespace (`eth0` participant/frontend, `eth1` backend, `eth2` inference).
- API and Nginx containers share the gateway network namespace.
- Inference uses the API provider configuration supplied by `.env.production`.
- PostgreSQL and Redis remain the existing persistent data services.

The local gateway shapes egress on the participant-facing and inference-facing interfaces. The configured one-way delay is applied on both outbound legs and is therefore cumulative across those two legs. This is a virtual laboratory topology, not a physical two-NIC gateway. It shapes the chatbot path through the published local app port; it does not shape arbitrary Windows desktop traffic.

## WP4 asset contract

The active study set is 12 task assets: four supplied staged prompts (twin paradox, moral reasoning, resource allocation and creative task) plus eight rubric-backed tasks (factual explanation, structured summarisation, multi-step reasoning, instruction following, code comprehension, information extraction, planning and translation). Two behavioural profiles are included: high and low extraversion.

The experiment start endpoint seeds discovered files and SHA-256 provenance into PostgreSQL. Python asset files are parsed as literal constants; they are never imported or executed. Each participant keeps one behavioural profile across tasks; task order and model/network conditions are counterbalanced. After consent, participant assignment is automatic.

## Validation and calibration

Run:

```powershell
.\ops\verify_full_lab.ps1
```

Network calibration (10 repeats per profile):

```powershell
docker compose --env-file .env.production exec gateway python /opt/qoe-gateway/run_full_calibration.py --repeats 10
```

This calibration records gateway acknowledgements, qdisc counters, ICMP RTT/loss and iPerf3 throughput. It does not generate synthetic LLM timing results. TTFT, ITL, TPOT and end-to-end inference timings must be measured from real participant API streams and their stored telemetry.

## WP1-WP6 scope and scientific boundaries

- WP1: virtual gateway, NetEm, packet capture, iPerf3 and clock-offset tooling.
- WP2: provider-backed LLM/SLM streaming, configuration freeze and timing telemetry.
- WP3: instrumented React/FastAPI/PostgreSQL/Redis event and trace collection.
- WP4: 12 task assets, rubrics, behavioural profiles, NASA-TLX raw ratings and local P.852-aligned supplemental QoE items.
- WP5: repeated network calibration and pilot-validation reporting.
- WP6: research export, blinded rubric scoring, statistical analysis and participant-grouped predictive validation.

The local one-laptop lab supports software integration, controlled network calibration and pilot preparation. It cannot prove a physical two-machine LAN path, recruit participants, obtain institutional ethics approval, or create genuine human-study observations. The local QoE supplement is not a verbatim or certified P.852 instrument. Browser HTTPS RTT is an application-level measurement, not packet-level jitter. The analysis pipeline skips predictive validation when sample-size thresholds are not met.
