import unittest
from types import SimpleNamespace

from app.research_export import (
    build_profile_comparison_rows,
    flatten_physical_lan_batch_tests,
    merge_physical_lan_batch_sources,
    normalize_inference_engine_metrics,
    build_data_validation_rows,
    profile_from_profile_event,
    resolve_physical_batch_session_metadata,
    unwrap_physical_lan_batch,
)


class ResearchExportNormalizationTests(unittest.TestCase):
    def setUp(self):
        self.hp_batch = {
            "schema_version": 1,
            "batch_id": "batch-001",
            "profile_application": {
                "profile_name": "response-profile-3",
                "latency_ms": 220,
                "jitter_ms": 55,
                "loss_pct": 1.8,
                "bandwidth_mbps": 2,
                "profile_applied_at_utc": "2026-12-31T10:00:00+00:00",
            },
            "udp_target_mbps": 20,
            "measurement": {
                "phase": "profile_applied",
                "batch_started_at_utc": "2026-12-31T10:00:01+00:00",
                "batch_finished_at_utc": "2026-12-31T10:00:10+00:00",
                "measurement_direction": "HP_egress_to_ASUS_ingress",
                "tests": {
                    "tcp_upload": {
                        "available": True,
                        "execution_status": "completed",
                        "attribution_status": "valid",
                        "attributed_profile": "response-profile-3",
                        "started_at_utc": "2026-12-31T10:00:01+00:00",
                        "finished_at_utc": "2026-12-31T10:00:04+00:00",
                        "result": {"end": {
                            "sum_sent": {"bits_per_second": 2_000_000, "bytes": 1000, "packets": 20},
                            "sum_received": {"bits_per_second": 1_800_000, "bytes": 900, "packets": 18},
                        }},
                    },
                    "tcp_download": {
                        "available": True,
                        "execution_status": "completed",
                        "attribution_status": "valid",
                        "attributed_profile": "response-profile-3",
                        "result": {"end": {
                            "sum_sent": {"bits_per_second": 1_500_000},
                            "sum_received": {"bits_per_second": 1_400_000},
                        }},
                    },
                    "udp": {
                        "available": True,
                        "execution_status": "completed",
                        "attribution_status": "valid",
                        "attributed_profile": "response-profile-3",
                        "result": {"end": {
                            "sum_sent": {"bits_per_second": 2_000_000, "packets": 100},
                            "sum_received": {"bits_per_second": 1_700_000, "packets": 90},
                            "sum": {"jitter_ms": 12.5, "lost_percent": 10.0, "packets": 90},
                        }},
                    },
                },
            },
        }
        self.wrapper = {
            "source": "hp_windows_iperf3_client",
            "received_by_asus_at_utc": "2026-12-31T10:00:11+00:00",
            "measurement": self.hp_batch,
        }

    def test_response_profile_event_reads_profile_from_payload(self):
        profile = profile_from_profile_event("response_network_profile_applied", {
            "profile": {"name": "response-profile-3", "latency_ms": 220, "jitter_ms": 55,
                        "loss_pct": 1.8, "bandwidth_mbps": 2}
        })
        self.assertEqual(profile["name"], "response-profile-3")
        self.assertEqual(profile["latency_ms"], 220)

    def test_unwraps_relay_wrapper_and_nested_measurement(self):
        parsed = unwrap_physical_lan_batch(self.wrapper)
        self.assertEqual(parsed["batch_id"], "batch-001")
        self.assertEqual(parsed["phase"], "profile_applied")
        self.assertEqual(set(parsed["tests"]), {"tcp_upload", "tcp_download", "udp"})
        self.assertEqual(parsed["profile_application"]["latency_ms"], 220)

    def test_flattens_all_three_tests_with_receiver_metrics(self):
        parsed = unwrap_physical_lan_batch(self.wrapper)
        rows = flatten_physical_lan_batch_tests(parsed)
        by_name = {row["test_name"]: row for row in rows}
        self.assertEqual(len(rows), 3)
        self.assertAlmostEqual(by_name["tcp_upload"]["receiver_throughput_mbps"], 1.8)
        self.assertAlmostEqual(by_name["tcp_download"]["receiver_throughput_mbps"], 1.4)
        self.assertAlmostEqual(by_name["udp"]["receiver_throughput_mbps"], 1.7)
        self.assertAlmostEqual(by_name["udp"]["jitter_ms"], 12.5)
        self.assertAlmostEqual(by_name["udp"]["packet_loss_pct"], 10.0)

    def test_deduplicates_retries_but_preserves_observation_count(self):
        sample1 = SimpleNamespace(payload={"physical_lan_iperf3_samples": [self.wrapper]},
                                 session_id="session-1", experiment_id="experiment-1")
        sample2 = SimpleNamespace(payload={"physical_lan_iperf3_samples": [self.wrapper]},
                                 session_id="session-1", experiment_id="experiment-1")
        records = merge_physical_lan_batch_sources([], [(sample1, "P001"), (sample2, "P001")])
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["sample_observation_count"], 2)
        self.assertEqual(records[0]["persistence_status"], "recovered_from_sample_payload")

    def test_global_batch_dedup_preserves_original_and_receipt_session_ids(self):
        wrapper = {**self.wrapper}
        wrapper["measurement"] = {**self.hp_batch,
            "measurement": {**self.hp_batch["measurement"], "session_id": "original-session"}}
        original_receipt = SimpleNamespace(payload={"physical_lan_iperf3_samples": [wrapper]},
                                           session_id="original-session", experiment_id="experiment-1")
        later_receipt = SimpleNamespace(payload={"physical_lan_iperf3_samples": [wrapper]},
                                        session_id="later-session", experiment_id="experiment-1")
        records = merge_physical_lan_batch_sources([],
            [(original_receipt, "P001"), (later_receipt, "P001")])
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["session_id"], "original-session")
        self.assertEqual(records[0]["sample_observation_count"], 2)
        self.assertEqual(records[0]["sample_session_mismatch_observation_count"], 1)
        self.assertEqual(set(records[0]["sample_receipt_session_ids"]), {"original-session", "later-session"})
        self.assertEqual(records[0]["session_scope_count"], 2)

    def test_reconciles_dedicated_and_sample_record_without_duplicate_batch(self):
        db_row = SimpleNamespace(payload=self.wrapper, batch_id="batch-001", session_id="session-1",
                                 experiment_id="experiment-1", id="db-row-1")
        sample = SimpleNamespace(payload={"physical_lan_iperf3_samples": [self.wrapper]},
                                 session_id="session-1", experiment_id="experiment-1")
        records = merge_physical_lan_batch_sources([(db_row, "P001")], [(sample, "P001")])
        self.assertEqual(len(records), 1)
        self.assertTrue(records[0]["dedicated_db_persisted"])
        self.assertEqual(records[0]["sample_observation_count"], 1)
        self.assertEqual(records[0]["persistence_status"], "dedicated_db_and_sample_payload")

    def test_merges_duplicate_database_rows_for_replayed_batch_id(self):
        wrapper = {**self.wrapper}
        wrapper["measurement"] = {**self.hp_batch,
            "measurement": {**self.hp_batch["measurement"], "session_id": "original-session"}}
        db_original = SimpleNamespace(payload=wrapper, batch_id="batch-001",
            session_id="original-session", experiment_id="experiment-1", id="db-original")
        db_replay = SimpleNamespace(payload=wrapper, batch_id="batch-001",
            session_id="later-session", experiment_id="experiment-2", id="db-replay")
        records = merge_physical_lan_batch_sources([(db_original, "P001"), (db_replay, "P001")], [])
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["session_id"], "original-session")
        self.assertEqual(records[0]["dedicated_db_record_count"], 2)
        self.assertEqual(set(records[0]["dedicated_db_session_ids"]), {"original-session", "later-session"})

    def test_profile_comparison_builder_uses_same_batch_measurements(self):
        sample = SimpleNamespace(payload={
            "platform_context": {"active_network_profile": {
                "name": "response-profile-3", "latency_ms": 220, "jitter_ms": 55,
                "loss_pct": 1.8, "bandwidth_mbps": 2}},
            "icmp_burst": {"rtt_mean_ms": 240.0, "packet_loss_pct": 0.0},
        }, session_id="session-1", experiment_id="experiment-1")
        records = merge_physical_lan_batch_sources([], [(
            SimpleNamespace(payload={"physical_lan_iperf3_samples": [self.wrapper]},
                            session_id="session-1", experiment_id="experiment-1"), "P001")])
        history = [{"configured_profile_name": "response-profile-3",
                    "configured_latency_ms": 220, "configured_jitter_ms": 55,
                    "configured_packet_loss_pct": 1.8, "configured_bandwidth_mbps": 2}]
        rows = build_profile_comparison_rows(history, records, [(sample, "P001")])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["profile_name"], "response-profile-3")
        self.assertEqual(rows[0]["valid_iperf3_test_count"], 3)
        self.assertEqual(rows[0]["udp_sample_count"], 1)
        self.assertAlmostEqual(rows[0]["udp_median_jitter_ms"], 12.5)
        self.assertAlmostEqual(rows[0]["icmp_rtt_median_ms"], 240.0)

    def test_resolves_original_batch_session_not_later_receipt_session(self):
        record = {"session_id": "original-session", "experiment_id": "wrong-receipt-experiment",
                  "assignment_id": None, "participant_code": "P001"}
        session = SimpleNamespace(id="original-session", experiment_id="original-experiment",
                                  participant_id="user-1", active_assignment_id="assignment-1")
        resolved = resolve_physical_batch_session_metadata([record], [session], {"user-1": "P001"})
        self.assertTrue(resolved[0]["original_session_metadata_resolved"])
        self.assertEqual(resolved[0]["experiment_id"], "original-experiment")
        self.assertEqual(resolved[0]["assignment_id"], "assignment-1")

    def test_normalizes_vllm_native_metrics_and_keeps_server_api_boundaries_separate(self):
        metrics = normalize_inference_engine_metrics({
            "time_to_first_token_ms": 85.2,
            "time_to_first_content_token_ms": 102.4,
            "generation_time_ms": 1240.5,
            "queue_time_ms": 12.3,
            "mean_itl_ms": 9.1,
            "tokens_per_second": 103.2,
        }, provider="vllm", model="test-model",
            usage={"prompt_tokens": 42, "completion_tokens": 128, "total_tokens": 170},
            response_id="chatcmpl-abc", stream_delta_event_count=128,
            metrics_received_at_utc="2026-12-31T10:00:12+00:00")
        self.assertTrue(metrics["available"])
        self.assertEqual(metrics["source"], "vllm_per_request_metrics")
        self.assertAlmostEqual(metrics["time_to_first_token_ms"], 85.2)
        self.assertAlmostEqual(metrics["time_to_first_content_token_ms"], 102.4)
        self.assertAlmostEqual(metrics["scheduled_to_last_token_ms"], 1325.7)
        self.assertAlmostEqual(metrics["queue_to_last_token_ms"], 1338.0)
        self.assertEqual(metrics["mean_inter_token_delay_ms"], metrics["mean_itl_ms"])
        self.assertEqual(metrics["completion_tokens"], 128)
        self.assertEqual(metrics["stream_delta_event_count"], 128)
        self.assertFalse(metrics["per_token_inter_token_delay_series_available"])
        self.assertFalse(metrics["engine_wall_clock_timestamps_available"])
        self.assertIn("absolute engine wall-clock timestamps", metrics["engine_wall_clock_timestamp_unavailable_reason"])

    def test_missing_engine_metrics_are_not_filled_with_api_timings_or_zero(self):
        metrics = normalize_inference_engine_metrics(None, provider="groq", model="remote-model",
            usage={"prompt_tokens": 12, "completion_tokens": 9})
        self.assertFalse(metrics["available"])
        self.assertIsNone(metrics["time_to_first_token_ms"])
        self.assertIsNone(metrics["generation_time_ms"])
        self.assertEqual(metrics["completion_tokens"], 9)
        self.assertEqual(metrics["source"], "not_exposed_by_provider")


    def test_data_validation_separates_empty_and_zero_only_columns(self):
        rows = build_data_validation_rows([{
            "worksheet": "Example",
            "headers": ["missing", "real_zero", "observed"],
            "rows": [[None, 0, 4], ["", 0, 7]],
        }])
        checks = {(row["check"], row["value"]) for row in rows}
        self.assertIn(("entirely_empty_column", "missing"), checks)
        self.assertIn(("zero_only_column", "real_zero"), checks)
        self.assertNotIn(("entirely_empty_column", "observed"), checks)


    def test_internal_docker_iperf_probe_stays_disabled_unless_explicitly_enabled(self):
        from pathlib import Path
        source = (Path(__file__).resolve().parents[1] / "app" / "admin_extensions.py").read_text(encoding="utf-8")
        self.assertIn("if not settings.enable_internal_iperf3_probe or not configured_host:", source)
        self.assertIn('"measurement_scope": "internal_docker_inference_network"', source)
        self.assertNotIn('hosts = ["iperf3-server"]', source)


if __name__ == "__main__":
    unittest.main()
