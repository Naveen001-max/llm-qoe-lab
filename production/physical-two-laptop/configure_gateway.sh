#!/usr/bin/env bash
# Configure the admin laptop's native Ubuntu host as a two-NIC physical gateway.
# This does not configure Wi-Fi/WAN, change the default route, or touch Docker/WSL.
set -euo pipefail

: "${LAN_IF:?Set LAN_IF to the admin laptop's physical Ethernet NIC}"
: "${WAN_IF:?Set WAN_IF to the admin laptop's physical Wi-Fi NIC}"
: "${LAN_CIDR:=10.77.0.1/24}"
: "${LAN_PROFILE:=qoe-lab-physical-lan}"
[[ $EUID -eq 0 ]] || { echo "Run with sudo -E"; exit 2; }
[[ "$LAN_IF" != "$WAN_IF" ]] || { echo "LAN_IF and WAN_IF must be different physical NICs"; exit 2; }
command -v nmcli >/dev/null || { echo "NetworkManager/nmcli is required. Do not run this on a headless netplan-only host."; exit 2; }
command -v nft >/dev/null || { echo "Install nftables first: sudo apt install nftables"; exit 2; }

for dev in "$LAN_IF" "$WAN_IF"; do
  [[ -e "/sys/class/net/$dev" ]] || { echo "Interface not found: $dev"; ip -br link; exit 2; }
  [[ "$(cat "/sys/class/net/$dev/type")" == "1" ]] || { echo "$dev is not an Ethernet/Wi-Fi hardware link type"; exit 2; }
done
LAN_MAC="$(cat "/sys/class/net/$LAN_IF/address")"
WAN_MAC="$(cat "/sys/class/net/$WAN_IF/address")"
[[ "$LAN_MAC" != "$WAN_MAC" ]] || { echo "LAN/WAN MAC addresses unexpectedly match"; exit 2; }

python3 - "$LAN_CIDR" <<'PY'
import ipaddress,sys
ipaddress.ip_interface(sys.argv[1])
PY

WAN_ROUTE="$(ip -4 route show default | head -n1)"
[[ -n "$WAN_ROUTE" ]] || { echo "No IPv4 default route exists. Connect the WAN Wi-Fi first."; exit 2; }
WAN_ROUTE_DEV="$(awk '{for(i=1;i<=NF;i++) if($i=="dev"){print $(i+1);exit}}' <<<"$WAN_ROUTE")"
[[ "$WAN_ROUTE_DEV" == "$WAN_IF" ]] || {
  echo "Default route currently uses '$WAN_ROUTE_DEV', not WAN_IF '$WAN_IF'. Refusing to change routing."; exit 2;
}

cat <<INFO
Physical gateway configuration to apply:
  Admin laptop WAN (unchanged): $WAN_IF  [$WAN_MAC]
  Admin laptop LAN:             $LAN_IF  [$LAN_MAC] -> $LAN_CIDR
  Existing default route:       $WAN_ROUTE
  Participant laptop:           set Ethernet to 10.77.0.2/24, gateway 10.77.0.1

This enables IPv4 forwarding and NAT from the isolated participant Ethernet subnet
through the admin laptop's Wi-Fi. It does not alter Docker or WSL adapters.
INFO
read -r -p 'Type CONFIGURE-PHYSICAL-QOE-GATEWAY to continue: ' answer
[[ "$answer" == "CONFIGURE-PHYSICAL-QOE-GATEWAY" ]] || { echo "Cancelled."; exit 1; }

apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y network-manager nftables iproute2 ethtool tcpdump curl jq iperf3

# Back up any existing NetworkManager profile with this name before replacing it.
if nmcli -t -f NAME connection show | grep -Fxq "$LAN_PROFILE"; then
  nmcli connection delete "$LAN_PROFILE"
fi
nmcli connection add type ethernet ifname "$LAN_IF" con-name "$LAN_PROFILE" \
  ipv4.method manual ipv4.addresses "$LAN_CIDR" ipv4.never-default yes \
  ipv6.method disabled connection.autoconnect yes
nmcli connection up "$LAN_PROFILE"

install -d -m 0755 /etc/sysctl.d
cat > /etc/sysctl.d/99-qoe-physical-gateway.conf <<SYSCTL
net.ipv4.ip_forward=1
net.ipv4.conf.all.rp_filter=0
net.ipv4.conf.default.rp_filter=0
net.ipv4.conf.${LAN_IF}.rp_filter=0
net.ipv4.conf.${WAN_IF}.rp_filter=0
SYSCTL
sysctl --system >/dev/null

LAN_NET="$(python3 - "$LAN_CIDR" <<'PY'
import ipaddress,sys
print(ipaddress.ip_interface(sys.argv[1]).network)
PY
)"
# Dedicated named tables; do not flush the host's complete firewall ruleset.
nft list table inet qoe_physical 2>/dev/null && nft delete table inet qoe_physical || true
nft list table ip qoe_physical_nat 2>/dev/null && nft delete table ip qoe_physical_nat || true
nft -f - <<NFT
table inet qoe_physical {
  chain forward {
    type filter hook forward priority -5; policy accept;
    iifname "$LAN_IF" oifname "$WAN_IF" ip saddr $LAN_NET accept
    iifname "$WAN_IF" oifname "$LAN_IF" ip daddr $LAN_NET ct state established,related accept
  }
}
table ip qoe_physical_nat {
  chain postrouting {
    type nat hook postrouting priority srcnat; policy accept;
    oifname "$WAN_IF" ip saddr $LAN_NET masquerade
  }
}
NFT

cat > /etc/systemd/system/qoe-physical-forwarding.service <<'UNIT'
[Unit]
Description=LLM QoE physical two-laptop forwarding rules
After=NetworkManager.service nftables.service
Wants=NetworkManager.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/sysctl -w net.ipv4.ip_forward=1
ExecStart=/usr/sbin/nft -f /etc/nftables.d/qoe-physical-forwarding.nft

[Install]
WantedBy=multi-user.target
UNIT
# Persist only this lab's own rules, without flushing unrelated firewall tables.
install -d -m 0755 /etc/nftables.d
nft list table inet qoe_physical > /etc/nftables.d/qoe-physical-forwarding.nft
nft list table ip qoe_physical_nat >> /etc/nftables.d/qoe-physical-forwarding.nft
# Use a small explicit loader because `nft list table` output includes table declarations.
cat > /usr/local/sbin/qoe-physical-firewall <<'LOADER'
#!/usr/bin/env bash
set -euo pipefail
if ! nft list table inet qoe_physical >/dev/null 2>&1 || ! nft list table ip qoe_physical_nat >/dev/null 2>&1; then
  nft -f /etc/nftables.d/qoe-physical-forwarding.nft
fi
LOADER
chmod 0755 /usr/local/sbin/qoe-physical-firewall
sed -i 's#ExecStart=/usr/sbin/nft -f /etc/nftables.d/qoe-physical-forwarding.nft#ExecStart=/usr/local/sbin/qoe-physical-firewall#' /etc/systemd/system/qoe-physical-forwarding.service
if command -v ufw >/dev/null 2>&1 && ufw status | grep -q "Status: active"; then
  ufw route allow in on "$LAN_IF" out on "$WAN_IF" from "$LAN_NET"
fi
systemctl daemon-reload
systemctl enable --now qoe-physical-forwarding.service

echo
ip -br addr show dev "$LAN_IF"
ip -br addr show dev "$WAN_IF"
ip -4 route show default
sysctl net.ipv4.ip_forward
nft list table inet qoe_physical
nft list table ip qoe_physical_nat
printf '\nGateway LAN address: %s\n' "${LAN_CIDR%/*}"
printf 'Set participant Windows Ethernet IPv4 to 10.77.0.2, mask 255.255.255.0, gateway 10.77.0.1, DNS 1.1.1.1.\n'
printf 'Keep participant Wi-Fi disconnected during the controlled path test.\n'
