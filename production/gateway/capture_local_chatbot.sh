#!/bin/sh
set -eu
OUT="${1:-/results/chatbot-traffic-$(date -u +%Y%m%dT%H%M%SZ).pcap}"
IFACE="${2:-any}"
echo "Capturing on $IFACE to $OUT. PCAP can contain prompts, responses, cookies or identifiers; protect and delete it under your approved data-handling policy."
exec tcpdump -i "$IFACE" -s 0 -w "$OUT"
