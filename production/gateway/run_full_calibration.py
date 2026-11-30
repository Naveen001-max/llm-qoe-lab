#!/usr/bin/env python3
"""Repeated WP5 network calibration for the single-laptop gateway.

Run inside the gateway service:
  docker compose --env-file .env.production exec gateway python /opt/qoe-gateway/run_full_calibration.py --repeats 10

This script measures gateway application, ICMP and iPerf3 network behaviour only.
LLM TTFT/ITL/E2E measurements must come from actual participant streams recorded by the API.
"""
import argparse
import csv
import datetime
import json
import os
import re
import statistics
import subprocess
import urllib.request
from pathlib import Path

PROFILES = [
    {"name":"baseline","latency_ms":0,"jitter_ms":0,"loss_pct":0,"bandwidth_mbps":0},
    {"name":"moderate","latency_ms":100,"jitter_ms":20,"loss_pct":1,"bandwidth_mbps":50},
    {"name":"high_delay","latency_ms":250,"jitter_ms":30,"loss_pct":1,"bandwidth_mbps":25},
    {"name":"constrained","latency_ms":100,"jitter_ms":50,"loss_pct":3,"bandwidth_mbps":5},
]

def request(url, data=None, headers=None, timeout=240):
    raw = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=raw, headers=headers or {},
                                 method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return response.read()

def ping(host):
    proc = subprocess.run(
        ["ping", "-c", "10", "-i", "0.2", "-W", "2", host],
        capture_output=True, text=True, timeout=35
    )
    output = proc.stdout + proc.stderr
    loss = re.search(r"([0-9.]+)% packet loss", output)
    rtt = re.search(r"rtt min/avg/max/(?:mdev|stddev) = ([0-9.]+)/([0-9.]+)/([0-9.]+)/([0-9.]+) ms", output)
    return {
        "packet_loss_pct": float(loss.group(1)) if loss else None,
        "rtt_min_ms": float(rtt.group(1)) if rtt else None,
        "rtt_avg_ms": float(rtt.group(2)) if rtt else None,
        "rtt_max_ms": float(rtt.group(3)) if rtt else None,
        "rtt_mdev_ms": float(rtt.group(4)) if rtt else None,
        "return_code": proc.returncode,
    }

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeats", type=int, default=10)
    parser.add_argument("--out", default="/results")
    args = parser.parse_args()
    if args.repeats < 1 or args.repeats > 100:
        parser.error("--repeats must be between 1 and 100")
    output_dir = Path(args.out)
    output_dir.mkdir(parents=True, exist_ok=True)
    token_path = Path(os.getenv("QOE_GATEWAY_TOKEN_FILE", "/run/gateway-token/token"))
    token = token_path.read_text(encoding="utf-8").strip()
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
    rows = []
    report = {
        "started_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "repeats": args.repeats,
        "measurement_scope": "network_only; inference metrics are captured from real participant API streams",
        "profiles": [],
    }
    try:
        for profile in PROFILES:
            ack = json.loads(request("http://127.0.0.1:8090/profile", profile, headers).decode())
            before = json.loads(request("http://127.0.0.1:8090/status", headers=headers).decode())
            samples = []
            for repeat in range(1, args.repeats + 1):
                ping_result = ping("iperf3-server")
                iperf = subprocess.run(
                    ["iperf3", "-c", "iperf3-server", "-t", "8", "-J"],
                    capture_output=True, text=True, timeout=25
                )
                try:
                    iperf_json = json.loads(iperf.stdout) if iperf.returncode == 0 else {"error": iperf.stderr[-500:]}
                except json.JSONDecodeError:
                    iperf_json = {"error": "iperf3 returned invalid JSON", "stderr": iperf.stderr[-500:]}
                end = iperf_json.get("end", {})
                sent = end.get("sum_sent", {})
                received = end.get("sum_received", {})
                row = {
                    "profile": profile["name"],
                    "repeat": repeat,
                    "icmp_rtt_min_ms": ping_result["rtt_min_ms"],
                    "icmp_rtt_avg_ms": ping_result["rtt_avg_ms"],
                    "icmp_rtt_max_ms": ping_result["rtt_max_ms"],
                    "icmp_rtt_mdev_ms": ping_result["rtt_mdev_ms"],
                    "icmp_packet_loss_pct": ping_result["packet_loss_pct"],
                    "iperf_sent_mbps": sent.get("bits_per_second", 0) / 1_000_000,
                    "iperf_received_mbps": received.get("bits_per_second", 0) / 1_000_000,
                    "iperf_error": iperf_json.get("error"),
                }
                rows.append(row)
                samples.append(row)
            after = json.loads(request("http://127.0.0.1:8090/status", headers=headers).decode())
            report["profiles"].append({
                "profile": profile,
                "gateway_ack": ack,
                "gateway_status_before": before,
                "gateway_status_after": after,
                "samples": samples,
                "summary": {
                    "icmp_rtt_avg_ms": statistics.mean([x["icmp_rtt_avg_ms"] for x in samples if x["icmp_rtt_avg_ms"] is not None]) if any(x["icmp_rtt_avg_ms"] is not None for x in samples) else None,
                    "icmp_packet_loss_pct": statistics.mean([x["icmp_packet_loss_pct"] for x in samples if x["icmp_packet_loss_pct"] is not None]) if any(x["icmp_packet_loss_pct"] is not None for x in samples) else None,
                    "iperf_received_mbps": statistics.mean([x["iperf_received_mbps"] for x in samples]) if samples else None,
                },
            })
            (output_dir / "calibration-results.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    finally:
        baseline = {"latency_ms":0,"jitter_ms":0,"loss_pct":0,"bandwidth_mbps":0}
        try:
            request("http://127.0.0.1:8090/profile", baseline, headers)
        except Exception:
            pass
        report["completed_at_utc"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        (output_dir / "calibration-results.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    with (output_dir / "calibration-results.csv").open("w", newline="", encoding="utf-8") as handle:
        if rows:
            writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    print(json.dumps({"output": str(output_dir), "network_samples": len(rows),
                      "profiles": len(PROFILES), "repeats": args.repeats}, indent=2))

if __name__ == "__main__":
    main()
