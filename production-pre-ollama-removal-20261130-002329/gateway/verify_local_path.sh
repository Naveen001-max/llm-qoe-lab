#!/bin/sh
set -eu
printf "== Shared network namespace ==\n"
ip -br link
printf "== Addresses and routes ==\n"
ip -br addr
ip route
printf "== Target qdiscs ==\n"
for dev in eth0 eth2; do
  tc -s qdisc show dev "$dev"
done
printf "== Gateway agent health ==\n"
curl -fsS http://127.0.0.1:8090/health
printf "\n== API readiness in the shared namespace ==\n"
curl -fsS http://127.0.0.1:8080/health/ready
printf "\n== Ollama endpoint ==\n"
curl -fsS http://ollama:11434/api/version
printf "\n== iPerf3 endpoint ==\n"
ping -c 3 iperf3-server
iperf3 -c iperf3-server -t 3 -J > /tmp/qoe-iperf3.json
head -c 1200 /tmp/qoe-iperf3.json
printf "\nLocal path checks complete. Use a real participant stream and the admin live-profile control to verify chatbot response traffic.\n"
