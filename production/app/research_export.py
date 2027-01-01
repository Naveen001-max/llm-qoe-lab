"""Pure normalization helpers for reproducible LLM-QoE research exports.

These helpers deliberately keep inference-engine telemetry separate from API,
client, browser, and network observations. They are safe to use in offline tests.
"""
from __future__ import annotations

from datetime import datetime, timezone
import math
from typing import Any, Iterable


PARTICIPANT_NETWORK_EXPORT_FIELDS = ['sample_id', 'agent_sample_id', 'participant_session_status', 'participant_session_finalized', 'session_id', 'experiment_id', 'participant_code', 'assignment_id', 'trace_id', 'request_id', 'agent_version', 'operating_system', 'sample_interval_seconds', 'interface_count', 'active_interfaces_json', 'interface_snapshot_json', 'primary_interface_is_up', 'primary_interface_link_speed_reported', 'primary_interface_mtu', 'primary_interface_bytes_sent_delta', 'primary_interface_bytes_received_delta', 'primary_interface_measurement_source', 'wifi_diagnostics_json', 'icmp_burst_json', 'icmp_burst_age_seconds', 'active_tests_json', 'active_tests_near_end_json', 'sampled_at_utc', 'received_at_utc', 'client_monotonic_ms', 'clock_offset_ms_server_minus_client', 'clock_uncertainty_ms', 'clock_sync_source', 'adapter_name', 'interface_type', 'hardware_interface', 'link_speed_mbps', 'rx_traffic_rate_mbps', 'tx_traffic_rate_mbps', 'bytes_received_total', 'bytes_sent_total', 'packets_received', 'packets_sent', 'errors_in', 'errors_out', 'drops_in', 'drops_out', 'configured_profile_name', 'configured_latency_ms', 'configured_jitter_ms', 'configured_packet_loss_pct', 'configured_bandwidth_mbps', 'configured_word_delay_ms', 'configured_dynamic_profile', 'configured_dynamic_stage', 'gateway_profile_event_type', 'gateway_profile_event_at_utc', 'gateway_profile_applied', 'gateway_profile_verified', 'applied_latency_ms', 'applied_jitter_ms', 'applied_packet_loss_pct', 'applied_bandwidth_mbps', 'gateway_profile_verification_json', 'gateway_ack_json', 'configured_profile_json', 'active_network_profile_json', 'applied_profile_json', 'icmp_target_host', 'icmp_probes_sent', 'icmp_probes_received', 'icmp_rtt_mean_ms', 'icmp_rtt_min_ms', 'icmp_rtt_max_ms', 'icmp_rtt_stddev_ms', 'icmp_mean_abs_consecutive_rtt_delta_ms', 'icmp_packet_loss_pct', 'tcp_upload_baseline_mbps', 'tcp_download_baseline_mbps', 'udp_jitter_baseline_ms', 'udp_packet_loss_baseline_pct', 'udp_throughput_baseline_mbps', 'tcp_upload_near_end_mbps', 'tcp_download_near_end_mbps', 'udp_jitter_near_end_ms', 'udp_packet_loss_near_end_pct', 'udp_throughput_near_end_mbps', 'sample_source', 'physical_lan_iperf3_json', 'physical_lan_batch_observation_count', 'physical_lan_unique_batch_count', 'physical_lan_latest_batch_id', 'physical_lan_latest_phase', 'physical_lan_latest_profile_name', 'physical_lan_latest_profile_applied_at_utc', 'physical_lan_latest_configured_latency_ms', 'physical_lan_latest_configured_jitter_ms', 'physical_lan_latest_configured_packet_loss_pct', 'physical_lan_latest_configured_bandwidth_mbps', 'physical_lan_tcp_upload_receiver_mbps', 'physical_lan_tcp_download_receiver_mbps', 'physical_lan_udp_receiver_mbps', 'physical_lan_udp_jitter_ms', 'physical_lan_udp_packet_loss_pct', 'physical_lan_udp_packets_sent', 'physical_lan_udp_packets_received', 'payload_json', 'experiment_name', 'task_code', 'previous_configured_profile_json', 'network_mode', 'applied_immediately', 'will_apply_on_next_response', 'dynamic_stage', 'elapsed_seconds', 'automatic', 'word_delay_semantics', 'qdisc_start_snapshot_json']


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def profile_from_profile_event(event_type: str | None, payload: Any) -> dict:
    """Return the response profile from the event payload using the DB event type."""
    data = _dict(payload)
    for key in ("new_configured_profile", "configured_network_profile", "network_profile",
                "configured_profile", "requested_profile"):
        value = data.get(key)
        if isinstance(value, dict) and value:
            return value
    if event_type in {"network_profile_applied", "response_network_profile_applied"}:
        value = data.get("profile")
        return value if isinstance(value, dict) else {}
    return {}


def normalize_inference_engine_metrics(
    raw_metrics: Any,
    *,
    provider: str | None = None,
    model: str | None = None,
    usage: Any = None,
    response_id: str | None = None,
    stream_delta_event_count: int | None = None,
    metrics_received_at_utc: str | None = None,
) -> dict:
    """Normalize server-native per-request timing metrics without fabricating values.

    vLLM v0.34.0 names are mapped directly. The SSE event count is explicitly
    labelled as an API-decoded provider event count, not a model token count.
    """
    metrics = _dict(raw_metrics)
    usage_data = _dict(usage)
    has_native_values = any(_finite_number(metrics.get(key)) is not None for key in (
        "time_to_first_token_ms", "time_to_first_content_token_ms",
        "generation_time_ms", "queue_time_ms", "mean_itl_ms", "tokens_per_second"))
    source = ("vllm_per_request_metrics" if (has_native_values and (provider or "").lower() == "vllm")
              else "provider_native_metrics_object" if has_native_values
              else "vllm_metrics_not_returned" if (provider or "").lower() == "vllm"
              else "not_exposed_by_provider")
    ttft = _finite_number(metrics.get("time_to_first_token_ms"))
    ttfc = _finite_number(metrics.get("time_to_first_content_token_ms"))
    generation = _finite_number(metrics.get("generation_time_ms"))
    queue = _finite_number(metrics.get("queue_time_ms"))
    mean_itl = _finite_number(metrics.get("mean_itl_ms"))
    tokens_per_second = _finite_number(metrics.get("tokens_per_second"))
    prompt_tokens = usage_data.get("prompt_tokens")
    completion_tokens = usage_data.get("completion_tokens")
    total_tokens = usage_data.get("total_tokens")
    if total_tokens is None and prompt_tokens is not None and completion_tokens is not None:
        try:
            total_tokens = int(prompt_tokens) + int(completion_tokens)
        except (TypeError, ValueError):
            total_tokens = None
    try:
        prompt_tokens = int(prompt_tokens) if prompt_tokens is not None else None
    except (TypeError, ValueError):
        prompt_tokens = None
    try:
        completion_tokens = int(completion_tokens) if completion_tokens is not None else None
    except (TypeError, ValueError):
        completion_tokens = None
    try:
        total_tokens = int(total_tokens) if total_tokens is not None else None
    except (TypeError, ValueError):
        total_tokens = None

    return {
        "available": has_native_values,
        "unavailable_reason": (None if has_native_values else
            "The provider returned a metrics object, but all server-native timing fields were null/unavailable."
            if metrics else
            "No native per-request metrics object was returned by the selected provider; server-native timings remain null."),
        "source": source,
        "provider": provider,
        "engine_name": ("vLLM" if (metrics and (provider or "").lower() == "vllm")
                        else "provider-reported engine (unverified)" if metrics else None),
        "model": model,
        "provider_response_id": response_id,
        "time_to_first_token_ms": ttft,
        "time_to_first_content_token_ms": ttfc,
        "queue_time_ms": queue,
        "generation_time_ms": generation,
        "mean_itl_ms": mean_itl,
        "mean_inter_token_delay_ms": mean_itl,
        "inter_token_delay_semantics": "Alias of vLLM mean_itl_ms; the API does not expose a separate per-token delay series.",
        "tokens_per_second": tokens_per_second,
        "scheduled_to_last_token_ms": (ttft + generation)
            if ttft is not None and generation is not None else None,
        "queue_to_last_token_ms": (queue + ttft + generation)
            if queue is not None and ttft is not None and generation is not None else None,
        "scheduled_to_first_content_token_ms": ttfc,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "stream_delta_event_count": stream_delta_event_count,
        "stream_delta_event_count_semantics": (
            "Count of non-empty content delta SSE events decoded by the API from the inference server; "
            "not a token count and not a browser/network packet count."
            if stream_delta_event_count is not None else None
        ),
        "per_token_inter_token_delay_series_ms": None,
        "per_token_inter_token_delay_series_available": False,
        "per_token_timing_unavailable_reason": (
            "vLLM v0.34.0 per-request response exposes mean_itl_ms, not individual token timestamps."
            if metrics else "No native per-request metrics object was returned by the selected provider."
        ),
        "engine_wall_clock_timestamps_available": False,
        "engine_wall_clock_timestamp_unavailable_reason": (
            "vLLM v0.34.0 per-request metrics response exposes server-native durations, not absolute engine wall-clock timestamps. "
            "API request/receipt/completion timestamps are exported separately and explicitly labelled API-observed."
        ),
        "metrics_received_at_utc_api_observed": metrics_received_at_utc,
        "raw_metrics": metrics or None,
        "semantics": {
            "time_to_first_token_ms": "vLLM scheduler-start to first generated token; server-native duration.",
            "time_to_first_content_token_ms": "vLLM scheduler-start to first non-empty text content token; may be later than TTFT when reasoning/tool-call tokens precede text.",
            "queue_time_ms": "vLLM scheduler queue duration; server-native duration.",
            "generation_time_ms": "vLLM decode duration from first output token to last output token; excludes queue and TTFT/prefill.",
            "mean_itl_ms": "vLLM server-native mean inter-token latency; null for single-token output when not available.",
            "tokens_per_second": "vLLM server-reported output token throughput over the inference interval.",
            "scheduled_to_last_token_ms": "Derived as vLLM TTFT plus vLLM generation_time_ms; excludes scheduler queue time.",
            "queue_to_last_token_ms": "Derived as vLLM queue_time_ms plus TTFT plus generation_time_ms; server-side queued-to-last-token duration.",
        },
    }


def unwrap_physical_lan_batch(raw_batch: Any) -> dict:
    """Unwrap ASUS relay envelope -> HP batch -> measurement -> tests.

    Supports the current nested payload and older direct-batch payloads.
    """
    envelope = _dict(raw_batch)
    batch = envelope if envelope.get("batch_id") else _dict(envelope.get("measurement"))
    if not batch:
        batch = envelope
    inner = _dict(batch.get("measurement")) or batch
    tests = _dict(inner.get("tests")) or _dict(batch.get("tests"))
    profile = _dict(batch.get("profile_application")) or _dict(envelope.get("profile_application"))
    return {
        "envelope": envelope,
        "batch": batch,
        "measurement": inner,
        "tests": tests,
        "profile_application": profile,
        "measurement_session_id": (inner.get("session_id") or profile.get("session_id")
                                    or batch.get("session_id") or envelope.get("session_id")),
        "batch_id": str(batch.get("batch_id") or envelope.get("batch_id") or "").strip() or None,
        "phase": inner.get("phase") or batch.get("phase"),
        "batch_started_at_utc": inner.get("batch_started_at_utc") or batch.get("batch_started_at_utc"),
        "batch_finished_at_utc": inner.get("batch_finished_at_utc") or batch.get("batch_finished_at_utc"),
        "measurement_direction": inner.get("measurement_direction") or batch.get("measurement_direction"),
        "physical_interface_mac": batch.get("physical_interface_mac") or inner.get("physical_interface_mac"),
        "udp_target_mbps": batch.get("udp_target_mbps") or envelope.get("udp_target_mbps"),
        "received_by_asus_at_utc": envelope.get("received_by_asus_at_utc") or envelope.get("received_at_utc"),
    }


def merge_physical_lan_batch_sources(db_rows: Iterable, sample_rows: Iterable) -> list[dict]:
    """Deduplicate globally by batch_id and retain original/receipt session provenance.

    The ASUS durable spool can replay an old HP batch during a later participant
    session. The batch's embedded session_id is the measurement's original scope;
    the ParticipantNetworkSample.session_id is only the session that received it.
    """
    merged: dict[str, dict] = {}

    def ensure_record(batch_id: str, parsed: dict, participant_code: str | None) -> dict:
        if batch_id not in merged:
            original_session = parsed.get("measurement_session_id")
            merged[batch_id] = {
                **parsed,
                "batch_id": batch_id,
                "session_id": original_session,
                "session_attribution_source": ("embedded_batch_measurement_session_id" if original_session else None),
                "experiment_id": None,
                "assignment_id": None,
                "participant_code": participant_code or "UNKNOWN",
                "batch_record_id": None,
                "batch_record_ids": [],
                "dedicated_db_persisted": False,
                "dedicated_db_record_count": 0,
                "dedicated_db_session_ids": [],
                "sample_observation_count": 0,
                "sample_receipt_timestamps": [],
                "sample_receipt_session_ids": [],
                "sample_session_mismatch_observation_count": 0,
                "raw_payload": {},
            }
        record = merged[batch_id]
        if not record.get("session_id") and parsed.get("measurement_session_id"):
            record["session_id"] = parsed.get("measurement_session_id")
        return record

    for batch_row, participant_code in db_rows:
        parsed = unwrap_physical_lan_batch(getattr(batch_row, "payload", None))
        batch_id = parsed.get("batch_id") or getattr(batch_row, "batch_id", None)
        if not batch_id:
            continue
        record = ensure_record(str(batch_id), parsed, participant_code)
        record["dedicated_db_persisted"] = True
        record["dedicated_db_record_count"] += 1
        record["batch_record_ids"].append(getattr(batch_row, "id", None))
        record["dedicated_db_session_ids"].append(getattr(batch_row, "session_id", None))
        record["batch_record_id"] = record["batch_record_id"] or getattr(batch_row, "id", None)
        # The payload's embedded measurement session takes precedence over the
        # row's session_id, which may reflect a later spool-receipt session.
        if parsed.get("measurement_session_id"):
            record["session_id"] = parsed.get("measurement_session_id")
            record["session_attribution_source"] = "embedded_batch_measurement_session_id"
        elif not record.get("session_id") and getattr(batch_row, "session_id", None):
            record["session_id"] = getattr(batch_row, "session_id", None)
            record["session_attribution_source"] = "dedicated_db_session_id_fallback"
        record["experiment_id"] = record.get("experiment_id") or getattr(batch_row, "experiment_id", None)
        record["assignment_id"] = record.get("assignment_id") or getattr(batch_row, "assignment_id", None)
        if not record.get("raw_payload"):
            record["raw_payload"] = getattr(batch_row, "payload", None) or {}

    for sample_row, participant_code in sample_rows:
        sample_payload = _dict(getattr(sample_row, "payload", None))
        batches = sample_payload.get("physical_lan_iperf3_samples") or []
        if not isinstance(batches, list):
            continue
        for raw_batch in batches:
            parsed = unwrap_physical_lan_batch(raw_batch)
            batch_id = parsed.get("batch_id")
            if not batch_id:
                continue
            record = ensure_record(str(batch_id), parsed, participant_code)
            original_session = parsed.get("measurement_session_id") or record.get("session_id")
            receipt_session = getattr(sample_row, "session_id", None)
            if original_session:
                record["session_id"] = original_session
                if parsed.get("measurement_session_id"):
                    record["session_attribution_source"] = "embedded_batch_measurement_session_id"
            elif receipt_session:
                original_session = receipt_session
                record["session_id"] = receipt_session
                record["session_attribution_source"] = "sample_receipt_session_id_fallback"
            record["sample_observation_count"] += 1
            if receipt_session and receipt_session not in record["sample_receipt_session_ids"]:
                record["sample_receipt_session_ids"].append(receipt_session)
            if receipt_session and original_session and str(receipt_session) != str(original_session):
                record["sample_session_mismatch_observation_count"] += 1
            received = parsed.get("received_by_asus_at_utc")
            if received:
                record["sample_receipt_timestamps"].append(received)
            record["experiment_id"] = record.get("experiment_id") or getattr(sample_row, "experiment_id", None)
            if not record.get("raw_payload"):
                record["raw_payload"] = raw_batch

    records = list(merged.values())
    records.sort(key=lambda item: (
        str(item.get("batch_started_at_utc") or ""),
        str(item.get("session_id") or ""),
        str(item.get("batch_id") or ""),
    ))
    for record in records:
        record["persistence_status"] = (
            "dedicated_db_and_sample_payload" if record["dedicated_db_persisted"] and record["sample_observation_count"]
            else "dedicated_db_only" if record["dedicated_db_persisted"]
            else "recovered_from_sample_payload"
        )
        record["session_attribution_source"] = record.get("session_attribution_source") or "session_id_unavailable"
        record["session_scope_count"] = len({
            str(value) for value in (record.get("session_id"), *record.get("sample_receipt_session_ids", []),
                                     *record.get("dedicated_db_session_ids", [])) if value
        })
    return records


def flatten_physical_lan_batch_tests(record: dict) -> list[dict]:
    """Produce one row per TCP upload, TCP reverse/download, or UDP test."""
    tests = _dict(record.get("tests"))
    rows = []
    for test_name, test_value in tests.items():
        test = _dict(test_value)
        result = _dict(test.get("result"))
        end = _dict(result.get("end"))
        sent = _dict(end.get("sum_sent"))
        received = _dict(end.get("sum_received"))
        summary = _dict(end.get("sum"))
        receiver = received or summary
        sender_bps = _finite_number(sent.get("bits_per_second"))
        receiver_bps = _finite_number(receiver.get("bits_per_second"))
        if receiver_bps is None:
            receiver_bps = _finite_number(end.get("bits_per_second"))
        jitter = summary.get("jitter_ms")
        if jitter is None:
            jitter = received.get("jitter_ms", sent.get("jitter_ms"))
        loss = summary.get("lost_percent")
        if loss is None:
            loss = received.get("lost_percent", sent.get("lost_percent"))
        test_start = _dict(_dict(result.get("start")).get("test_start"))
        reverse = bool(test_start.get("reverse")) or test_name == "tcp_download"
        traffic_direction = "ASUS_to_HP" if reverse else "HP_to_ASUS"
        receiver_side = "HP" if traffic_direction == "ASUS_to_HP" else "ASUS"
        rows.append({
            "test_name": test_name,
            "traffic_direction": traffic_direction,
            "receiver_side": receiver_side,
            "reverse_mode": reverse,
            "test_started_at_utc": test.get("started_at_utc"),
            "test_finished_at_utc": test.get("finished_at_utc"),
            "attribution_status": test.get("attribution_status"),
            "attributed_profile": test.get("attributed_profile"),
            "profile_at_test_start": test.get("profile_at_test_start"),
            "profile_at_test_end": test.get("profile_at_test_end"),
            "profile_transition_id": test.get("profile_transition_id"),
            "udp_target_mbps": record.get("udp_target_mbps") if test_name == "udp" else None,
            "throughput_mbps": receiver_bps / 1_000_000 if receiver_bps is not None else None,
            "receiver_throughput_mbps": receiver_bps / 1_000_000 if receiver_bps is not None else None,
            "sender_throughput_mbps": sender_bps / 1_000_000 if sender_bps is not None else None,
            "jitter_ms": _finite_number(jitter),
            "packet_loss_pct": _finite_number(loss),
            "packets_sent": sent.get("packets"),
            "packets_received": received.get("packets", summary.get("packets")),
            "bytes_sent": sent.get("bytes"),
            "bytes_received": received.get("bytes", summary.get("bytes")),
            "execution_status": test.get("execution_status"),
            "available": test.get("available"),
            "test_result_json": test,
        })
    return rows


def build_profile_comparison_rows(profile_history_rows: Iterable[dict],
                                  physical_batch_records: Iterable[dict],
                                  participant_sample_rows: Iterable) -> list[dict]:
    """Build comparable profile-level summaries shared by XLSX and CSV exports."""
    from statistics import median, mean

    configs: dict[str, dict] = {}
    for history in profile_history_rows:
        name = history.get("configured_profile_name") or history.get("profile_name")
        if name:
            configs.setdefault(str(name), {
                "latency_ms": history.get("configured_latency_ms", history.get("latency_ms")),
                "jitter_ms": history.get("configured_jitter_ms", history.get("jitter_ms")),
                "loss_pct": history.get("configured_packet_loss_pct", history.get("loss_pct")),
                "bandwidth_mbps": history.get("configured_bandwidth_mbps", history.get("bandwidth_mbps")),
            })

    test_groups: dict[str, dict] = {}
    for record in physical_batch_records:
        profile = _dict(record.get("profile_application"))
        profile_name = profile.get("profile_name") or profile.get("name")
        if profile_name:
            configs.setdefault(str(profile_name), {
                "latency_ms": profile.get("latency_ms"), "jitter_ms": profile.get("jitter_ms"),
                "loss_pct": profile.get("loss_pct"), "bandwidth_mbps": profile.get("bandwidth_mbps"),
            })
        for test in flatten_physical_lan_batch_tests(record):
            attributed = test.get("attributed_profile")
            if not attributed:
                continue
            group = test_groups.setdefault(str(attributed), {
                "valid": [], "transition_overlap": [],
                "tcp_upload": [], "tcp_download": [], "udp": [],
            })
            if test.get("attribution_status") == "valid":
                group["valid"].append(test)
                if test.get("test_name") in {"tcp_upload", "tcp_download", "udp"}:
                    group[test["test_name"]].append(test)
            elif test.get("attribution_status") == "transition_overlap":
                group["transition_overlap"].append(test)

    icmp_groups: dict[str, dict] = {}
    for sample_row, _participant_code in participant_sample_rows:
        payload = _dict(getattr(sample_row, "payload", None))
        platform = _dict(payload.get("platform_context"))
        active = _dict(platform.get("active_network_profile") or platform.get("configured_network_profile"))
        name = active.get("name")
        icmp = _dict(payload.get("icmp_burst") or payload.get("icmp"))
        rtt = _finite_number(icmp.get("rtt_mean_ms"))
        if not name or rtt is None:
            continue
        if name not in configs and not any(active.get(key) is not None for key in
                ("latency_ms", "jitter_ms", "loss_pct", "bandwidth_mbps")):
            # Ignore transient placeholders such as pending-response-profile.
            continue
        group = icmp_groups.setdefault(str(name), {"rtt": [], "loss": []})
        group["rtt"].append(rtt)
        loss = _finite_number(icmp.get("packet_loss_pct"))
        if loss is not None:
            group["loss"].append(loss)
        configs.setdefault(str(name), {
            "latency_ms": active.get("latency_ms"), "jitter_ms": active.get("jitter_ms"),
            "loss_pct": active.get("loss_pct"), "bandwidth_mbps": active.get("bandwidth_mbps"),
        })

    rows = []
    note = ("Configured latency is one-way HP egress delay; ICMP is round-trip RTT and is not equivalent. "
            "Configured jitter and receiver-measured UDP jitter are different statistics. "
            "Configured bandwidth is a cap; achieved TCP/UDP throughput is an outcome. "
            "TCP reverse/download traffic is ASUS-to-HP; TCP upload and UDP are HP-to-ASUS.")
    for name in sorted(set(configs) | set(test_groups) | set(icmp_groups)):
        config = configs.get(name) or {}
        tests = test_groups.get(name) or {}
        tcp_up = [_finite_number(item.get("receiver_throughput_mbps")) for item in tests.get("tcp_upload", [])]
        tcp_up = [value for value in tcp_up if value is not None]
        tcp_down = [_finite_number(item.get("receiver_throughput_mbps")) for item in tests.get("tcp_download", [])]
        tcp_down = [value for value in tcp_down if value is not None]
        udp_rows = tests.get("udp", [])
        udp_tp = [_finite_number(item.get("receiver_throughput_mbps")) for item in udp_rows]
        udp_tp = [value for value in udp_tp if value is not None]
        udp_jitter = [_finite_number(item.get("jitter_ms")) for item in udp_rows]
        udp_jitter = [value for value in udp_jitter if value is not None]
        udp_loss = [_finite_number(item.get("packet_loss_pct")) for item in udp_rows]
        udp_loss = [value for value in udp_loss if value is not None]
        icmp = icmp_groups.get(name) or {"rtt": [], "loss": []}
        rows.append({
            "profile_name": name,
            "configured_latency_ms": config.get("latency_ms"),
            "configured_jitter_ms": config.get("jitter_ms"),
            "configured_packet_loss_pct": config.get("loss_pct"),
            "configured_bandwidth_mbps": config.get("bandwidth_mbps"),
            "valid_iperf3_test_count": len(tests.get("valid", [])),
            "transition_overlap_test_count": len(tests.get("transition_overlap", [])),
            "tcp_upload_sample_count": len(tcp_up),
            "tcp_upload_median_receiver_mbps": median(tcp_up) if tcp_up else None,
            "tcp_download_sample_count": len(tcp_down),
            "tcp_download_median_receiver_mbps": median(tcp_down) if tcp_down else None,
            "udp_sample_count": len(udp_rows),
            "udp_median_receiver_mbps": median(udp_tp) if udp_tp else None,
            "udp_median_jitter_ms": median(udp_jitter) if udp_jitter else None,
            "udp_median_packet_loss_pct": median(udp_loss) if udp_loss else None,
            "icmp_rtt_sample_count": len(icmp.get("rtt", [])),
            "icmp_rtt_median_ms": median(icmp["rtt"]) if icmp.get("rtt") else None,
            "icmp_rtt_mean_ms": mean(icmp["rtt"]) if icmp.get("rtt") else None,
            "icmp_packet_loss_sample_count": len(icmp.get("loss", [])),
            "icmp_packet_loss_median_pct": median(icmp["loss"]) if icmp.get("loss") else None,
            "comparison_interpretation": note,
        })
    return rows


def resolve_physical_batch_session_metadata(records: Iterable[dict], session_rows: Iterable,
                                             participant_codes_by_id: dict | None = None) -> list[dict]:
    """Resolve a batch's embedded original session to its authoritative experiment/assignment."""
    participant_codes_by_id = participant_codes_by_id or {}
    sessions = {str(getattr(item, "id", "")): item for item in session_rows}
    for record in records:
        session = sessions.get(str(record.get("session_id") or ""))
        if session is None:
            record["original_session_metadata_resolved"] = False
            record["assignment_id"] = None
            continue
        record["original_session_metadata_resolved"] = True
        record["experiment_id"] = getattr(session, "experiment_id", None)
        record["assignment_id"] = (getattr(session, "active_assignment_id", None)
                                   or record.get("assignment_id"))
        participant_id = getattr(session, "participant_id", None)
        if participant_id in participant_codes_by_id:
            record["participant_code"] = participant_codes_by_id[participant_id]
    return list(records)


def build_data_validation_rows(worksheet_summaries: Iterable[dict]) -> list[dict]:
    """Summarize completeness and suspicious empty/zero-only columns per export sheet.

    Each summary is {"worksheet": str, "headers": list[str], "rows": iterable[sequence]}.
    Blank values are not converted to zero; genuine numeric zeroes are reported
    separately so that a zero-only field is not silently treated as missing.
    """
    report: list[dict] = []
    for summary in worksheet_summaries:
        name = str(summary.get("worksheet") or "Unknown")
        headers = list(summary.get("headers") or [])
        rows = [list(row) for row in (summary.get("rows") or [])]
        report.append({
            "section": "WORKSHEET_SUMMARY",
            "worksheet": name,
            "check": "data_record_count",
            "value": len(rows),
            "status": "PASS",
            "details": f"{len(headers)} columns; counts exclude the two header/category rows.",
        })
        report.append({
            "section": "WORKSHEET_SUMMARY",
            "worksheet": name,
            "check": "column_count",
            "value": len(headers),
            "status": "PASS",
            "details": "Number of exported field columns.",
        })
        for index, header in enumerate(headers):
            values = [row[index] if index < len(row) else None for row in rows]
            present = [value for value in values if value is not None and value != ""]
            if not present:
                report.append({
                    "section": "COLUMN_QUALITY", "worksheet": name,
                    "check": "entirely_empty_column", "value": header,
                    "status": "REVIEW",
                    "details": "No non-empty values in this export. Determine whether not collected, not applicable, unsupported, or an exporter defect.",
                })
            elif all(isinstance(value, (int, float)) and not isinstance(value, bool) and value == 0
                     for value in present):
                report.append({
                    "section": "COLUMN_QUALITY", "worksheet": name,
                    "check": "zero_only_column", "value": header,
                    "status": "REVIEW",
                    "details": "All reported numeric values are genuine zeroes; verify that zero is a valid measured outcome rather than a default.",
                })
    return report
