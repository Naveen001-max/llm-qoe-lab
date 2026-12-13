# Two-physical-laptop experiment mode

This is the native-host physical network mode. It is separate from the Docker/WSL2 development mode. Do not claim physical-path data until the verification steps below pass.

## Physical topology

```text
ADMIN LAPTOP — native Ubuntu (not WSL2)
  Intel Wi-Fi / WAN (DHCP from router)
          ^  Internet / cloud platform / LLM provider
          |  WAN egress: tc/netem
          |  WAN ingress: IFB + tc/netem
  Ubuntu routing + IPv4 forwarding + NAT
          |
  Realtek Ethernet / LAN: 10.77.0.1/24
          |
          | physical Ethernet cable
          v
PARTICIPANT LAPTOP — Windows 11
  Realtek Ethernet: 10.77.0.2/24, gateway 10.77.0.1
  Participant browser + Windows network agent
          |
          +---- HTTPS to the cloud-hosted LLM QoE Lab
```

The cloud-hosted application is outside the two-laptop gateway. The participant browser's HTTPS/SSE traffic to the platform must route through the admin laptop. The cloud backend then calls the LLM provider; its streamed response is relayed to the participant through the same physical gateway path. The participant agent separately records Windows NIC counters/Wi-Fi diagnostics and its configured probes. The gateway records qdisc configuration/counters. These are distinct measurement sources.

**Important:** if the API/backend runs on the admin laptop itself, its LLM-provider requests originate from the admin laptop and do not represent a participant-to-cloud routed path. For the topology above, the participant-facing app/API must be hosted remotely (for example, a Vercel frontend plus a separately hosted FastAPI service and managed database/cache). Vercel alone does not host the persistent FastAPI service or the privileged gateway. Do not report a physical Windows–Linux–Cloud path until the remote API hostname is used by the participant and packet capture confirms the path.

## Hardware roles

- Admin laptop: boot native Ubuntu 24.04; Wi-Fi is WAN and physical Ethernet is LAN. WSL2 interfaces are not used.
- Participant laptop: Windows 11; use physical Ethernet to the admin laptop. Disconnect participant Wi-Fi during controlled runs so Windows cannot choose a bypass route.
- Router: provides upstream Internet to admin Wi-Fi. It is not the experiment gateway.

The Ubuntu installer below preserves the existing Wi-Fi default route and does not configure Docker/WSL. Connect admin Wi-Fi first. Identify interfaces with `ip -br link`, `nmcli device status`, and `ethtool -i <interface>`; do not guess names.

## 1. Configure admin Ubuntu as physical gateway

Copy this directory to native Ubuntu. Set actual interface names:

```bash
ip -br link
nmcli device status
sudo -E env LAN_IF=enp3s0 WAN_IF=wlp2s0 LAN_CIDR=10.77.0.1/24 \
  bash configure_gateway.sh
```

Replace `enp3s0` and `wlp2s0` with the actual physical Ethernet and Wi-Fi interface names. The script requires NetworkManager, checks that the current default route uses `WAN_IF`, leaves that route unchanged, gives the LAN Ethernet `10.77.0.1/24`, enables forwarding, and adds a dedicated NAT/forwarding ruleset. It asks for a confirmation phrase before changing settings. It does not flush the full firewall ruleset. If UFW or another host firewall has a forwarding-drop rule, explicitly permit forwarding from the participant LAN to WAN before testing.

Connect the participant laptop's Ethernet port to the admin laptop's Ethernet port. On participant Windows, set the Ethernet IPv4 properties:

- IP: `10.77.0.2`
- Subnet mask: `255.255.255.0`
- Default gateway: `10.77.0.1`
- DNS: `1.1.1.1` (or another approved resolver)

Disconnect participant Wi-Fi for the controlled run. Verify `ipconfig` shows the Ethernet default gateway as `10.77.0.1` and no competing default route.

## 2. Install the existing Linux NetEm agent on native Ubuntu

The existing `gateway/agent.py` supports a single physical WAN interface plus IFB ingress. Set `WAN_IF` to the admin laptop's Wi-Fi interface; do not include the participant LAN interface in `QOE_TC_INTERFACES` because IFB on WAN already shapes both directions of the routed participant flow.

Prepare a TLS certificate/key for the gateway agent and a high-entropy random token. Then, from `production/gateway`:

```bash
sudo -E env WAN_IF=wlp2s0 \
  QOE_GATEWAY_TOKEN='REPLACE_WITH_A_LONG_RANDOM_SECRET' \
  GATEWAY_TLS_CERT=/path/to/gateway.crt \
  GATEWAY_TLS_KEY=/path/to/gateway.key \
  bash install_agent.sh
```

Use the real Wi-Fi interface name. For the cloud-control-plane variant, bind the agent only to loopback and expose it through an outbound private tunnel. After `install_agent.sh` completes, install the loopback-only service:

```bash
sudo install -m 0644 ../physical-two-laptop/qoe-gateway-agent-loopback.service /etc/systemd/system/qoe-gateway-agent.service
sudo systemctl daemon-reload
sudo systemctl restart qoe-gateway-agent
sudo ss -lntp | grep ':8090'
```

The listener must show `127.0.0.1:8090`, not `0.0.0.0:8090`. Configure the private tunnel to forward its HTTPS hostname to `https://127.0.0.1:8090` and validate the local origin certificate (or use a tunnel-origin certificate). Do not disable TLS verification in the cloud API. Configure the API's `GATEWAY_CONTROL_URL` to the public HTTPS tunnel hostname and `GATEWAY_TOKEN` to the same high-entropy secret. The gateway agent's `/profile` endpoint is privileged.

## 3. Verify the actual traffic path before collecting data

On the participant Windows laptop:

```powershell
Get-NetIPConfiguration
route print -4
Test-NetConnection YOUR_PLATFORM_HOSTNAME -Port 443
tracert -d YOUR_PLATFORM_HOST_IP
```

The participant's default route must use `10.77.0.1`. On admin Ubuntu, run:

```bash
sudo env LAN_IF=enp3s0 WAN_IF=wlp2s0 \
  PLATFORM_HOST=your-platform.example.com \
  bash verify_physical_path.sh
```

During the 15-second capture, participant-generated HTTPS traffic must be visible on the admin Wi-Fi WAN interface. Confirm interface byte counters increase on both physical NICs. Confirm `sysctl net.ipv4.ip_forward` is `1`. Apply a non-zero test profile from the admin dashboard and verify `tc qdisc show dev <WAN_IF>` and `tc qdisc show dev qoeifb0`; then remove impairment and verify baseline. Run the participant's platform request again and confirm measured RTT/throughput changes are observed independently of the configured qdisc values.

Only after these checks pass should the run be labelled `physical_two_laptop_verified`. If route, packet capture, or qdisc verification fails, label the data `physical_path_unverified` and do not claim the experiment was generated successfully.

## 4. Measurement and dataset semantics

| Source | Captures | Does not prove |
|---|---|---|
| Windows participant agent | Physical NIC byte/packet counters, RX/TX traffic-rate estimates, link rate, Wi-Fi diagnostics where available, ICMP RTT/loss, optional iPerf3 TCP throughput and UDP jitter/loss | End-to-end available bandwidth from link speed; ICMP loss is not necessarily application packet loss; RTT delta is not RFC UDP jitter |
| Linux gateway `tc -s` | Per-qdisc bytes, packets, drops, overlimits, requeues; live configured delay/jitter/loss/rate | Per-flow counters; actual packet jitter; end-to-end application outcome |
| Linux `tcpdump` | Packet timestamps, addresses/ports and packet lengths for the capture interface | Payload contents should not be collected; capture alone does not identify LLM token timing |
| Browser/API stream telemetry | Client TTFT, stream event gaps, response duration/bytes/chunks and provider-reported token counts where available | Model-internal token timing unless provider explicitly exposes it |
| iPerf3 | TCP achieved throughput; UDP throughput, jitter and datagram loss between the participant and the configured server | Internet-wide bandwidth or a generic measurement of all traffic |

Do not merge configured impairments with measured outcomes. Do not replace unavailable fields with zero. Keep legacy Docker/WSL captures in a separate dataset and mark them `virtual_or_local_path`; do not combine them with physical participant measurements.

## 5. Rollback

- Restore participant Ethernet to DHCP/automatic and reconnect its Wi-Fi.
- On admin Ubuntu, remove only the lab's nft tables: `sudo nft delete table inet qoe_physical` and `sudo nft delete table ip qoe_physical_nat`.
- Disable forwarding: `sudo sysctl -w net.ipv4.ip_forward=0` (only if this host is not routing anything else).
- Remove the lab LAN profile: `sudo nmcli connection delete qoe-lab-physical-lan`.
- Reset qdiscs through the authenticated gateway API/profile reset path before stopping the agent.

Do not run this on a shared/campus network without explicit network-owner approval.
