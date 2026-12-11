# Research Dataset — Data Dictionary

The canonical export is `/api/admin/export/study.json`; the chronological event ledger is `/api/admin/export/events.jsonl`; the request-level CSV is `/api/admin/export/requests.csv`.

| Group | Fields | Meaning / caution |
|---|---|---|
| Identity | participant_id | Pseudonymous participant code; no username in research exports |
| Study | experiment_id, protocol_version, ethics_approval_ref, seed | Experiment and approved protocol context |
| Trace | trace_id, assignment_id, task_code | Unique participant-task trace and assigned condition |
| Model | model_arm, repository, revision, engine_version, config_sha256, image digest | Frozen inference configuration |
| Network | latency_ms, jitter_ms, loss_pct, bandwidth_mbps | Configured impairment profile, not measured values |
| Server performance | ttft_ms, itl_mean_ms, tpot_ms, queue_time_ms, e2e_latency_ms | Server-observed. `queue_time_ms` is API semaphore admission wait, not vLLM scheduler queue. ITL is inter-SSE-output event gap unless token-per-event is confirmed. `tpot_ms` is an end-to-end post-first-output estimate; use vLLM's `request_time_per_output_token_seconds` histogram for engine TPOT. |
| Client performance | client_chat_ttft_ms, client_first_render_frame_ms, client_click_to_first_chunk_ms, client_chat_e2e_ms, client_click_to_completion_ms | Browser-observed using performance.now/requestAnimationFrame |
| Streaming | output_tokens, chunk_count, response_bytes, response_chars, finish_reason | output_tokens is provider usage; chunk count is application SSE delta events; bytes are UTF-8 response text bytes |
| Network measurements | ping RTT min/avg/max/mdev/loss, iPerf3 throughput, WAN egress and IFB ingress `tc -s qdisc` counters, tshark packet inter-arrival variation | qdisc snapshots are taken after profile application and before baseline reset. Request-window deltas preserve each qdisc separately; never sum parent and child qdiscs because hierarchical qdiscs can count the same packet at multiple levels. The window includes a small amount of gateway-control-plane traffic and is not a pure application-packet count. ICMP RTT, HTTPS RTT, TCP throughput, qdisc counters and packet inter-arrival variation are distinct measures. vLLM Prometheus histograms are aggregate engine metrics and are not individually joined to a participant trace. |
| User workload | NASA-TLX raw score and six subscales | Unweighted Raw TLX mean; not weighted NASA-TLX |
| QoE | six P.852-aligned local supplemental items and aggregate | Local items; not a certified/verbatim P.852 instrument |
| Task quality | blinded rubric criterion scores and total score | Independent scorer ratings; retain scorer pseudonyms for ICC |
| Lifecycle | event_type, occurred_at, payload | Event ledger with UTC timestamps |

Always retain the raw export, the analysis script version, the frozen model manifest and the calibration report. Do not overwrite raw data with cleaned/derived values. Document missingness, exclusions, participant withdrawals and any protocol deviations.


## Windows participant-side network measurements

The `participant_network_samples` table and participant workbook `participant_network_sample` rows contain measurements collected by the participant's Windows agent. Important fields in the JSON payload include:

- `interface.primary_interface.interface_type`: Windows adapter category (`wifi`, `ethernet` or `other`).
- `interface.primary_interface.link_speed_mbps`: adapter-reported link speed, not an end-to-end throughput test.
- `interface.primary_interface.bytes_sent_total` / `bytes_received_total`: operating-system interface counters.
- `interface.primary_interface.tx_traffic_rate_mbps` / `rx_traffic_rate_mbps`: per-sample traffic-rate estimates calculated from counter deltas.
- `interface.wifi.signal_percent`, `channel`, `frequency_band`, `receive_rate_mbps`, `transmit_rate_mbps`: radio diagnostics where exposed by Windows.
- `icmp.rtt_ms`: ICMP RTT to the public research-platform host; it may be unavailable when ICMP is blocked.
- `active_tests.iperf3.tcp.throughput_mbps`: one-time startup TCP throughput to the configured participant-reachable measurement server.
- `active_tests.iperf3.udp.jitter_ms` and `packet_loss_pct`: one-time startup UDP iPerf3 results to that same server.

These values must not be merged with browser HTTPS RTT/goodput, internal Docker iPerf3, configured NetEm values or Linux gateway qdisc counters. The Windows agent does not collect SSID, BSSID, MAC address, local IP addresses, browsing history or packet contents. iPerf3 fields remain unavailable unless a dedicated external measurement server is configured and reachable.

## Experimental network condition verification (schema update)

The experimental condition is recorded separately from measured network outcomes.

- `configured_latency_ms`, `configured_jitter_ms`, `configured_packet_loss_pct`, `configured_bandwidth_mbps`: values selected by the administrator and assigned to the participant/task.
- `gateway_profile_applied`: whether the gateway controller reports successful execution of the shaping commands.
- `gateway_profile_verified`: whether a fresh `tc qdisc show` / `tc class show` inspection matched the requested values on both target-interface egress and IFB ingress.
- `applied_latency_ms`, `applied_jitter_ms`, `applied_packet_loss_pct`, `applied_bandwidth_mbps`: values read back from the live gateway qdisc configuration.
- `gateway_profile_verification_json`: per-interface expected/observed values, tolerances and verification evidence.
- `gateway_qdisc_measurement_json`: request-window counter deltas. These are bytes, packets, drops, overlimits and requeues, not direct measurements of delay, jitter or bandwidth.

A gateway command acknowledgement without a successful read-back is not labelled verified. Impaired participant sessions are blocked when the gateway claims to have applied a profile but live qdisc verification fails. Baseline-only sessions may still proceed when the gateway is unavailable; that state must remain explicit in the data.

## Participant-side Windows network measurements (schema update)

The Windows agent samples local adapter counters every five seconds and sends an ICMP burst of five probes every 30 seconds. The ICMP burst reports mean/minimum/maximum RTT, RTT standard deviation, mean absolute consecutive RTT delta and ICMP probe loss. The mean absolute RTT delta is an ICMP RTT-variation statistic; it is not UDP jitter. ICMP non-response can reflect host or firewall filtering and must not automatically be interpreted as application packet loss.

When a dedicated participant-reachable iPerf3 server and local `iperf3` executable are configured, the agent performs three-second TCP upload, TCP download (reverse mode) and UDP tests at session start and near session end. The UDP test reports iPerf3 jitter, loss and achieved throughput. These active tests are not run continuously during LLM interaction to avoid adding substantial measurement traffic to the participant connection.

Interpret the following separately:

- `link_speed_mbps`: negotiated adapter link rate, not internet bandwidth.
- `rx_traffic_rate_mbps` / `tx_traffic_rate_mbps`: observed interface traffic rate from byte-counter deltas, not available capacity.
- `tcp_upload_mbps` / `tcp_download_mbps`: achieved end-to-end throughput to the configured iPerf3 measurement server, not a theoretical access-link rate.
- `icmp_rtt_*`: ICMP path measurements to the research platform host.
- `udp_jitter_ms` / `udp_packet_loss_pct`: iPerf3 UDP measurements to the dedicated measurement server.

Every sample is linked to participant, experiment, assignment, trace and active request where available. The server attaches the configured profile and latest gateway application/verification event as `platform_context` to each participant sample. Missing values remain missing; they are not converted to zero.
