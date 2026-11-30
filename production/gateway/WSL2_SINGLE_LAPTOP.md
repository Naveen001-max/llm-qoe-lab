# Single-laptop WSL2-backed laboratory topology

This deployment runs a virtual gateway network namespace inside Docker's Linux/WSL2 kernel. The API and React/Nginx containers share that namespace. The gateway has stable interfaces `eth0` (participant/frontend network), `eth1` (internal database network), and `eth2` (inference network). NetEm egress shaping is applied to `eth0` and `eth2`, so participant-facing response traffic and API-to-inference traffic are shaped. In this local topology the configured one-way delay is applied on each of those two outbound legs; end-to-end added delay is therefore cumulative. IFB ingress redirection is disabled in the local profile to avoid counting the same path impairment again.

This is a single-laptop virtual emulator. It is not a substitute for a physical two-NIC gateway between two separate machines, and it does not claim that Windows desktop traffic outside the published chatbot port is shaped.

## Components

- `gateway` is the privileged-by-capability qdisc controller (`NET_ADMIN`, not `privileged`). It creates a random token in a dedicated Docker named volume. The API reads only this dedicated token file; existing `.env.production` credentials are not read or modified by the installer.
- `api` and `web` share the gateway network namespace. Nginx calls the API through `127.0.0.1:8080`.
- Inference requests use the provider/model configuration supplied through `.env.production`.
- `iperf3-server` provides a repeatable bandwidth-test endpoint.

## Network path

Browser -> published gateway namespace frontend interface -> Nginx -> API (loopback in the same namespace) -> configured API inference provider. The qdisc controller shapes the local chatbot path. Database and Redis traffic uses the backend interface and is not intentionally shaped.

## Measurements and limits

- Configured values: requested latency, jitter, loss and bandwidth.
- Applied values: gateway acknowledgement and `tc -s qdisc` counters.
- Measured values: browser HTTPS RTT, application-layer HTTP goodput, ICMP RTT/loss and iPerf3 throughput.
- HTTP RTT variation is not packet-level jitter. Packet-level inter-arrival jitter must be derived from PCAP/tshark or a dedicated packet probe. qdisc drop counters are not end-to-end packet loss.
- Provider-managed model weights cannot be assigned an immutable local model digest by this application.

## Two-machine migration

The same API gateway protocol remains available. Replace the local shared-namespace gateway with the external Ubuntu gateway agent and route the emulator and inference machine through its two physical NICs. Do not run both gateway modes simultaneously.
