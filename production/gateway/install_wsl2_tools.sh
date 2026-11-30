#!/usr/bin/env bash
set -euo pipefail
[[ "${EUID}" -eq 0 ]] || { echo "Run with sudo: sudo bash gateway/install_wsl2_tools.sh"; exit 2; }
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y iproute2 iptables nftables chrony wireshark-common tshark iperf3 tcpdump ethtool jq curl ca-certificates openssl python3 python3-venv
# WSL2 owns the system clock; chrony is installed as a client for offset/source verification.
if ! grep -q '^pool ' /etc/chrony/chrony.conf; then
  printf '\npool pool.ntp.org iburst\nmakestep 0.1 3\nrtcsync\n' >> /etc/chrony/chrony.conf
fi
if command -v systemctl >/dev/null 2>&1 && systemctl is-system-running >/dev/null 2>&1; then
  systemctl enable --now chrony || true
else
  service chrony restart || chronyd -q -f /etc/chrony/chrony.conf || true
fi
printf '\n== WSL2 clock status ==\n'
chronyc tracking || true
chronyc sources -v || true
printf '\nInstalled: tc/netem (iproute2), tshark, iperf3, tcpdump, chrony.\n'
