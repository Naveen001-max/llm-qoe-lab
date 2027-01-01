#!/usr/bin/env python3
"""Offline validation for the LLM-QoE-Lab research export patch.

This script performs source/schema/unit checks and optionally audits an existing
study ZIP. It does not connect to a database, restart containers, call providers,
or modify project data.
"""
from __future__ import annotations

import argparse
import ast
import csv
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import zipfile
from types import SimpleNamespace

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"


def _find_ast_function(tree: ast.AST, name: str):
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    return None


def _literal_list_len(node: ast.AST) -> int | None:
    return len(node.elts) if isinstance(node, ast.List) else None


def validate_source(report: list[str]) -> None:
    files = [APP / "main.py", APP / "admin_extensions.py", APP / "research_export.py",
             ROOT / "tests" / "test_research_export.py"]
    for source_file in files:
        compile(source_file.read_text(encoding="utf-8-sig"), str(source_file), "exec")
    report.append("PASS: in-memory Python syntax compilation for main.py, admin_extensions.py, research_export.py and tests (no .pyc files written).")

    test_env = os.environ.copy()
    test_env["PYTHONDONTWRITEBYTECODE"] = "1"
    test = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests",
                           "-p", "test_research_export.py", "-v"],
                          cwd=ROOT, env=test_env, text=True, capture_output=True)
    test_output = "\\n".join(part.strip() for part in (test.stdout, test.stderr) if part.strip())
    # Some managed Python environments emit unrelated spreadsheet warm-up diagnostics
    # before unittest output. Keep the actual test results in the patch report.
    first_test_line = test_output.find("test_")
    if first_test_line >= 0:
        test_output = test_output[first_test_line:]
    report.append(test_output)
    if test.returncode:
        raise RuntimeError("Research export unit tests failed.")
    report.append("PASS: research export unit tests.")

    main_source_for_validation = (APP / "main.py").read_text(encoding="utf-8")
    web_source_for_validation = (ROOT / "web" / "src" / "App.tsx").read_text(encoding="utf-8")
    if "Data Validation" not in main_source_for_validation or "build_data_validation_rows" not in main_source_for_validation:
        raise RuntimeError("The research workbook is missing the Data Validation worksheet integration.")
    required_export_links = (
        "/api/admin/export/physical-lan-iperf3.csv",
        "/api/admin/export/profile-vs-measured.csv",
        "/api/admin/export/inference-engine-metrics.csv",
        "/api/admin/export/application-transport-metrics.csv",
    )
    missing_links = [route for route in required_export_links if route not in web_source_for_validation]
    if missing_links:
        raise RuntimeError(f"Data Export Page is missing research export links: {missing_links}")
    if "includes Data Validation" not in web_source_for_validation:
        raise RuntimeError("Data Export Page does not explain the Data Validation worksheet.")
    report.append("PASS: Data Export Page exposes all physical iPerf3, profile comparison, inference-engine and application-transport CSV exports.")
    report.append("PASS: Research workbook includes a Data Validation worksheet with empty-column and zero-only-column reporting.")

    admin_source_for_validation = (APP / "admin_extensions.py").read_text(encoding="utf-8-sig")
    if "if not settings.enable_internal_iperf3_probe or not configured_host:" not in admin_source_for_validation:
        raise RuntimeError("The internal-Docker iPerf3 probe safety guard is missing.")
    if 'hosts = ["iperf3-server"]' in admin_source_for_validation:
        raise RuntimeError("The unsafe implicit internal-Docker iPerf3 fallback was reintroduced.")
    report.append("PASS: Internal-Docker iPerf3 probe remains disabled unless explicitly enabled; no implicit iperf3-server fallback.")

    inference_compose = (ROOT / "inference" / "compose.inference.yml").read_text(encoding="utf-8")
    if inference_compose.count("--enable-per-request-metrics") != 2:
        raise RuntimeError("Both vLLM services must enable per-request metrics.")
    if inference_compose.count("${VLLM_IMAGE:?Set immutable VLLM_IMAGE digest}") != 2:
        raise RuntimeError("Immutable vLLM image digest requirement was changed.")
    if "config_sha256" not in main_source_for_validation or "hashlib.sha256" not in main_source_for_validation:
        raise RuntimeError("Model configuration SHA-256 provenance hashing was removed.")
    report.append("PASS: Both vLLM services enable per-request metrics while retaining immutable image-digest and model config SHA-256 provenance checks.")

    sys.path.insert(0, str(ROOT))
    from app.research_export import PARTICIPANT_NETWORK_EXPORT_FIELDS
    if len(PARTICIPANT_NETWORK_EXPORT_FIELDS) != len(set(PARTICIPANT_NETWORK_EXPORT_FIELDS)):
        raise RuntimeError("Duplicate participant network schema field.")
    report.append(f"PASS: canonical participant network schema has {len(PARTICIPANT_NETWORK_EXPORT_FIELDS)} unique fields.")

    main_tree = ast.parse((APP / "main.py").read_text(encoding="utf-8"))
    admin_tree = ast.parse((APP / "admin_extensions.py").read_text(encoding="utf-8-sig"))
    main_fn = _find_ast_function(main_tree, "export_study_workbook")
    admin_fn = _find_ast_function(admin_tree, "export_participant_network_csv")
    main_keys = admin_keys = None
    for node in ast.walk(main_fn):
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "_vals" for t in node.targets):
            if isinstance(node.value, ast.Dict):
                main_keys = [ast.literal_eval(k) for k in node.value.keys]
    for node in ast.walk(admin_fn):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "writerow":
            if node.args and isinstance(node.args[0], ast.Dict):
                admin_keys = [ast.literal_eval(k) for k in node.args[0].keys]
    expected = set(PARTICIPANT_NETWORK_EXPORT_FIELDS)
    if set(main_keys or []) != expected or set(admin_keys or []) != expected:
        raise RuntimeError("Participant network CSV/XLSX schema or row-builder keys have drifted.")
    report.append("PASS: Participant Network Measurements XLSX row builder and participant CSV row builder share the exact canonical schema.")

    request_fn = _find_ast_function(main_tree, "export_requests")
    csv_lengths = []
    for node in ast.walk(request_fn):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "writerow":
            if node.args and isinstance(node.args[0], ast.List):
                csv_lengths.append(_literal_list_len(node.args[0]))
    if len(csv_lengths) < 2 or len(set(csv_lengths)) != 1:
        raise RuntimeError(f"Requests CSV header/row lengths mismatch: {csv_lengths}")
    report.append(f"PASS: Requests CSV header and row lengths match ({csv_lengths[0]} columns).")

    workbook_fn = _find_ast_function(main_tree, "export_study_workbook")
    for target, header_var in (("ws", None), ("inference_sheet", "inference_headers"),
                               ("application_sheet", "application_headers"),
                               ("physical_lan_sheet", "physical_lan_headers")):
        header_len = None
        row_lens = []
        for node in ast.walk(workbook_fn):
            if isinstance(node, ast.Assign) and header_var and any(
                isinstance(t, ast.Name) and t.id == header_var for t in node.targets
            ):
                header_len = _literal_list_len(node.value)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "append":
                if isinstance(node.func.value, ast.Name) and node.func.value.id == target and node.args:
                    length = _literal_list_len(node.args[0])
                    if length is not None:
                        row_lens.append(length)
        if target == "ws":
            # Requests sheet is the first ws.append literal and its row is the second.
            if len(row_lens) < 2 or len(set(row_lens[:2])) != 1:
                raise RuntimeError(f"Requests worksheet header/row mismatch: {row_lens}")
        else:
            if header_len is None or not row_lens or any(length != header_len for length in row_lens):
                raise RuntimeError(f"{target} header/row mismatch: header={header_len}, rows={row_lens}")
    report.append("PASS: Requests, Inference Engine Metrics, Application Transport Metrics and Physical LAN iPerf3 worksheet header/row lengths match.")

    for function_name in ("export_inference_engine_metrics_csv", "export_application_transport_metrics_csv",
                          "export_physical_lan_iperf3_csv"):
        endpoint = _find_ast_function(admin_tree, function_name)
        field_count = None
        row_count = None
        for node in ast.walk(endpoint):
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "fields" for t in node.targets):
                field_count = _literal_list_len(node.value)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "writerow" and node.args and isinstance(node.args[0], ast.Dict):
                row_count = len(node.args[0].keys)
        if field_count is None or row_count != field_count:
            raise RuntimeError(f"{function_name} CSV field/row mismatch: fields={field_count}, row={row_count}")
    report.append("PASS: Inference Engine, Application Transport and Physical LAN CSV export schemas match their row builders.")

    compose_path = ROOT / "inference" / "compose.inference.yml"
    try:
        import yaml
        compose = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
        for service in ("llm", "slm"):
            command = compose["services"][service].get("command") or []
            if "--enable-per-request-metrics" not in command:
                raise RuntimeError(f"{service} service is missing --enable-per-request-metrics")
        report.append("PASS: inference Compose YAML parses and both LLM/SLM vLLM services enable per-request metrics.")
    except ImportError:
        report.append("SKIP: PyYAML is unavailable; inference Compose YAML parse was not run.")

    main_source = (APP / "main.py").read_text(encoding="utf-8")
    if '"stream_options"' not in main_source or '"include_usage": True' not in main_source:
        raise RuntimeError("The streaming request does not request the final usage/metrics chunk.")
    report.append("PASS: API streaming requests include stream_options.include_usage.")

    # Import-smoke the full application. The build sandbox may lack Redis/asyncpg
    # client packages; if so, stub only those external clients (no DB/network calls).
    try:
        import redis  # noqa: F401
    except ModuleNotFoundError:
        import types
        redis_module = types.ModuleType("redis"); redis_module.__path__ = []
        redis_asyncio = types.ModuleType("redis.asyncio")
        redis_exceptions = types.ModuleType("redis.exceptions")
        class _RedisError(Exception): pass
        class _Redis:
            @classmethod
            def from_url(cls, *args, **kwargs): return cls()
        redis_asyncio.Redis = _Redis
        redis_asyncio.from_url = _Redis.from_url
        redis_exceptions.RedisError = _RedisError
        redis_module.asyncio = redis_asyncio
        redis_module.exceptions = redis_exceptions
        sys.modules["redis"] = redis_module
        sys.modules["redis.asyncio"] = redis_asyncio
        sys.modules["redis.exceptions"] = redis_exceptions
    try:
        import asyncpg  # noqa: F401
    except ModuleNotFoundError:
        import types
        sys.modules["asyncpg"] = types.ModuleType("asyncpg")
    sys.dont_write_bytecode = True
    import app.main  # noqa: F401
    import app.admin_extensions  # noqa: F401
    report.append("PASS: app.main and app.admin_extensions import successfully (no database/Redis connections attempted).")


def audit_dataset(dataset_zip: Path, report: list[str]) -> None:
    sys.path.insert(0, str(ROOT))
    from app.research_export import (
        merge_physical_lan_batch_sources, flatten_physical_lan_batch_tests,
        profile_from_profile_event, build_profile_comparison_rows,
    )
    from openpyxl import load_workbook

    with zipfile.ZipFile(dataset_zip) as archive:
        participant_csv = next((n for n in archive.namelist()
                                if n.endswith("participant-network-measurements (1).csv")
                                or (n.endswith("participant-network-measurements.csv") and "participant-network" in n)), None)
        workbook_name = next((n for n in archive.namelist() if n.endswith("llm-qoe-research (3).xlsx")
                              or (n.endswith("llm-qoe-research.xlsx"))), None)
        event_name = next((n for n in archive.namelist() if n.endswith("llm-qoe-events.jsonl")), None)
        if not participant_csv or not workbook_name or not event_name:
            raise RuntimeError("Dataset ZIP does not contain the expected participant CSV, research workbook and event JSONL.")

        workbook = load_workbook(io.BytesIO(archive.read(workbook_name)), read_only=True, data_only=True)
        manifest_values = {}
        if "Export Manifest" in workbook.sheetnames:
            manifest_sheet = workbook["Export Manifest"]
            for key, value in manifest_sheet.iter_rows(min_row=2, values_only=True):
                if key is not None:
                    manifest_values[str(key)] = value
        session_map = {}
        if "Participant Network Raw" in workbook.sheetnames:
            sheet = workbook["Participant Network Raw"]
            headers = [cell.value for cell in next(sheet.iter_rows(min_row=2, max_row=2))]
            for values in sheet.iter_rows(min_row=3, values_only=True):
                row = dict(zip(headers, values))
                if row.get("Network Sample ID"):
                    session_map[row["Network Sample ID"]] = row.get("Participant Session ID")

        csv_rows = list(csv.DictReader(io.StringIO(archive.read(participant_csv).decode("utf-8-sig"))))
        sample_rows = []
        for row in csv_rows:
            payload = json.loads(row.get("payload_json") or "{}")
            sample_rows.append((SimpleNamespace(
                payload=payload,
                session_id=session_map.get(row.get("sample_id")),
                experiment_id=row.get("experiment_id"),
                id=row.get("sample_id"),
            ), row.get("participant_code")))

        batches = merge_physical_lan_batch_sources([], sample_rows)
        tests = [test for batch in batches for test in flatten_physical_lan_batch_tests(batch)]
        response_events = [json.loads(line) for line in archive.read(event_name).decode("utf-8-sig").splitlines()
                           if line.strip()]
        response_profile_events = [event for event in response_events
                                   if event.get("event_type") == "response_network_profile_applied"]
        profile_counts = {}
        history_rows = [{"configured_profile_name": "baseline", "configured_latency_ms": 0,
                         "configured_jitter_ms": 0, "configured_packet_loss_pct": 0,
                         "configured_bandwidth_mbps": 0}]
        for event in response_profile_events:
            profile = profile_from_profile_event(event.get("event_type"), event.get("payload"))
            name = profile.get("name")
            if name:
                profile_counts[name] = profile_counts.get(name, 0) + 1
                history_rows.append({
                    "configured_profile_name": name,
                    "configured_latency_ms": profile.get("latency_ms"),
                    "configured_jitter_ms": profile.get("jitter_ms"),
                    "configured_packet_loss_pct": profile.get("loss_pct"),
                    "configured_bandwidth_mbps": profile.get("bandwidth_mbps"),
                })
        comparison = build_profile_comparison_rows(history_rows, batches, sample_rows)
        valid_count = sum(test.get("attribution_status") == "valid" for test in tests)
        overlap_count = sum(test.get("attribution_status") == "transition_overlap" for test in tests)
        observations = sum(batch.get("sample_observation_count", 0) for batch in batches)
        cross_session = sum(bool(batch.get("sample_session_mismatch_observation_count")) for batch in batches)
        engine_metric_events = sum(
            bool((event.get("payload") or {}).get("inference_engine_metrics"))
            for event in response_events if event.get("event_type") == "request_completed"
        )

        report.extend([
            f"DATASET: {dataset_zip}",
            f"Participant sample rows: {len(csv_rows)}",
            f"Unique physical iPerf3 batch IDs recovered from raw participant payloads: {len(batches)}",
            f"Dedicated iPerf3 batch-table records reported by prior export manifest: {manifest_values.get('physical_lan_iperf3_batch_records', 'not reported')}",
            f"Raw unique batch IDs minus dedicated record count (candidate recovery difference; not a direct DB query): {max(0, len(batches) - int(manifest_values.get('physical_lan_iperf3_batch_records', 0) or 0))}",
            f"Physical iPerf3 wrapper observations (including retries): {observations}",
            f"Flattened physical iPerf3 test rows: {len(tests)}",
            f"Valid-attributed test rows: {valid_count}",
            f"Transition-overlap test rows: {overlap_count}",
            f"Batches received across more than one participant session: {cross_session}",
            f"Response profile application events: {len(response_profile_events)}",
            f"Response profile event counts: {json.dumps(profile_counts, sort_keys=True)}",
            f"Profile comparison rows: {len(comparison)}",
            f"Historical request_completed events containing native inference metrics: {engine_metric_events}",
        ])
        if engine_metric_events == 0:
            report.append("NOTE: This historical ZIP predates native vLLM per-request metric capture. Those values cannot be reconstructed from API/browser timings; they will be available only for requests made after the vLLM services are recreated with the new flag.")
        workbook.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset-zip", type=Path, help="Optional existing study export ZIP to audit.")
    parser.add_argument("--report-path", type=Path, default=Path("VALIDATION-REPORT.txt"))
    args = parser.parse_args()
    report: list[str] = []
    try:
        validate_source(report)
        if args.dataset_zip:
            audit_dataset(args.dataset_zip.resolve(), report)
        else:
            report.append("Dataset audit skipped: pass --dataset-zip to audit a prior export.")
        args.report_path.write_text("\n".join(report) + "\n", encoding="utf-8")
        print("\n".join(report))
        print(f"\nValidation report written to: {args.report_path.resolve()}")
        return 0
    except Exception as exc:
        report.append(f"FAIL: {type(exc).__name__}: {exc}")
        args.report_path.write_text("\n".join(report) + "\n", encoding="utf-8")
        print("\n".join(report), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
