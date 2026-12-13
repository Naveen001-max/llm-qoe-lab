#!/usr/bin/env bash
# Run on the admin Ubuntu gateway while the participant is generating test traffic.
set -euo pipefail
: "${LAN_IF:?Set LAN_IF}"
: "${WAN_IF:?Set WAN_IF}"
: "${PARTICIPANT_IP:=10.77.0.2}"
: "${PLATFORM_HOST:?Set PLATFORM_HOST to the deployed platform hostname}"

PLATFORM_IP="$(getent ahostsv4 "$PLATFORM_HOST" | awk 'NR==1{print $1}')"
[[ -n "$PLATFORM_IP" ]] || { echo "Could not resolve PLATFORM_HOST=$PLATFORM_HOST"; exit 2; }

printf '== Interfaces ==\n'
ip -br addr show dev "$LAN_IF"
ip -br addr show dev "$WAN_IF"
printf '\n== Forwarding ==\n'
sysctl net.ipv4.ip_forward
printf '\n== Platform destination ==\n%s (%s)\n' "$PLATFORM_HOST" "$PLATFORM_IP"
printf '\n== Gateway route to platform ==\n'
ip -4 route get "$PLATFORM_IP"
printf '\n== Participant neighbour ==\n'
ip neigh show "$PARTICIPANT_IP" dev "$LAN_IF" || true
printf '\n== Gateway counters before ==\n'
ip -s link show dev "$LAN_IF"
ip -s link show dev "$WAN_IF"
printf '\n== Packet path proof ==\n'
echo "Start a participant HTTPS request now. Captures run on both physical NICs; correlate destination and timestamps."
timeout 15 tcpdump -ni "$LAN_IF" "host $PARTICIPANT_IP and host $PLATFORM_IP and tcp port 443" -tttt -c 30 > /tmp/qoe-lan-path-capture.txt 2>&1 &
LAN_CAPTURE_PID=$!
timeout 15 tcpdump -ni "$WAN_IF" "host $PLATFORM_IP and tcp port 443" -tttt -c 30 > /tmp/qoe-wan-path-capture.txt 2>&1 &
WAN_CAPTURE_PID=$!
wait "$LAN_CAPTURE_PID" || true
wait "$WAN_CAPTURE_PID" || true
cat /tmp/qoe-lan-path-capture.txt
cat /tmp/qoe-wan-path-capture.txt
printf '\n== Gateway counters after ==\n'
ip -s link show dev "$LAN_IF"
ip -s link show dev "$WAN_IF"
printf '\n== NetEm qdisc state ==\n'
tc -s qdisc show dev "$WAN_IF"
tc -s qdisc show dev qoeifb0 2>/dev/null || true
