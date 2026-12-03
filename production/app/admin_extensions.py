import asyncio, csv, hashlib, io, json, os, re
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from sqlalchemy import select, func, delete
from sqlalchemy.ext.asyncio import AsyncSession
from .db import get_db
from .models import (User, Experiment, Task, Assignment, Trace, ChatRequest, Event,
    Questionnaire, RubricScore, ModelSnapshot, ExperimentConsent, MoralDilemmaSession,
    StudyTaskSession, uid, utcnow)
from .security import admin_user
from .config import settings
from .protocol import NETWORK_PROFILES
from redis.asyncio import Redis

redis_client = Redis.from_url(settings.redis_url, decode_responses=True)

router = APIRouter(prefix="/api/admin", tags=["admin-extended"])
MAX_INSTRUCTION_BYTES = 10 * 1024 * 1024
ALLOWED_FILES = {".txt", ".md", ".markdown", ".json", ".py", ".pdf", ".docx"}

async def _read_instruction_file(file: UploadFile):
    name = (file.filename or "experiment-instructions.txt").replace("\\", "/").split("/")[-1]
    suffix = os.path.splitext(name)[1].lower()
    if suffix not in ALLOWED_FILES:
        raise HTTPException(415, "Supported experiment files: TXT, Markdown, JSON, Python source text, PDF and DOCX")
    raw = await file.read(MAX_INSTRUCTION_BYTES + 1)
    if not raw or len(raw) > MAX_INSTRUCTION_BYTES:
        raise HTTPException(413, "The instruction file must be between 1 byte and 10 MB")
    try:
        if suffix in {".txt", ".md", ".markdown", ".json", ".py"}:
            text = raw.decode("utf-8-sig")
        elif suffix == ".pdf":
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(raw))
            text = "\n".join(page.extract_text() or "" for page in reader.pages)
        else:
            from docx import Document
            document = Document(io.BytesIO(raw))
            text = "\n".join(paragraph.text for paragraph in document.paragraphs)
            for table in document.tables:
                text += "\n" + "\n".join(" | ".join(cell.text for cell in row.cells) for row in table.rows)
    except Exception as exc:
        raise HTTPException(422, f"Could not extract text from the uploaded file ({type(exc).__name__})")
    text = text.strip()
    if len(text) < 20:
        raise HTTPException(422, "The uploaded file contains too little extractable instruction text")
    if len(text) > 250_000:
        raise HTTPException(413, "Extracted experiment instructions exceed 250,000 characters; split the protocol into smaller files")
    return name, text, hashlib.sha256(raw).hexdigest()

@router.post("/experiments/register-file", status_code=201)
async def register_experiment_file(name: str = Form(...), file: UploadFile = File(...),
        db: AsyncSession = Depends(get_db), admin: User = Depends(admin_user)):
    clean_name = name.strip()
    if len(clean_name) < 3 or len(clean_name) > 240:
        raise HTTPException(422, "Experiment name must contain 3–240 characters")
    filename, instruction_text, digest = await _read_instruction_file(file)
    exp = Experiment(name=clean_name, description=f"Registered from {filename}",
        instructions_prompt=instruction_text, instruction_filename=filename,
        instruction_sha256=digest, protocol_version=settings.consent_version,
        seed=int(datetime.now(timezone.utc).strftime("%Y%m%d")), status="draft", created_by=admin.id)
    db.add(exp); await db.flush()
    task = Task(experiment_id=exp.id, task_code="EXP-001", title=clean_name,
        prompt=instruction_text, instructions=instruction_text,
        rubric=[], network_profile={}, model_arm="llm", task_order=1, active=True,
        asset_filename=filename, asset_sha256=digest)
    db.add(task); await db.commit(); await db.refresh(exp)
    return {"id": exp.id, "name": exp.name, "status": exp.status,
        "instruction_filename": filename, "instruction_sha256": digest,
        "task_count": 1, "message": "Experiment registered and available for explicit participant assignment."}

@router.post("/experiments/{experiment_id}/assign-participant")
async def assign_experiment_to_participant(experiment_id: str, body: dict,
        db: AsyncSession = Depends(get_db), admin: User = Depends(admin_user)):
    participant_id = str(body.get("participant_id") or "")
    exp = await db.get(Experiment, experiment_id)
    participant = await db.get(User, participant_id)
    if not exp: raise HTTPException(404, "Experiment not found")
    if not participant or participant.role != "participant" or not participant.active:
        raise HTTPException(404, "Select an existing active participant account")
    if not participant.consent_at or participant.consent_version != exp.protocol_version:
        raise HTTPException(409, "This participant must first accept the current consent version for this experiment")
    tasks = (await db.scalars(select(Task).where(Task.experiment_id == experiment_id, Task.active == True)
        .order_by(Task.task_order, Task.task_code))).all()
    if not tasks: raise HTTPException(409, "This experiment has no active tasks. Register its instruction file first.")
    existing = (await db.scalars(select(Assignment).where(Assignment.experiment_id == experiment_id,
        Assignment.participant_id == participant_id).order_by(Assignment.sequence_no))).all()
    all_participant_assignments = (await db.scalars(select(Assignment).where(
        Assignment.participant_id == participant_id).order_by(Assignment.sequence_no))).all()
    existing_task_ids = {a.task_id for a in existing}
    next_sequence = max([a.sequence_no for a in all_participant_assignments], default=0) + 1
    created = []
    for task in tasks:
        if task.id in existing_task_ids: continue
        condition = {"model_arm": "llm", "network_profile": dict(NETWORK_PROFILES[0]),
            "assignment_method": "admin-explicit-participant", "assigned_by": admin.id}
        assignment = Assignment(experiment_id=experiment_id, task_id=task.id,
            participant_id=participant_id, sequence_no=next_sequence, condition_order=next_sequence,
            condition=condition, status="assigned")
        db.add(assignment); created.append(assignment); next_sequence += 1
    # Activate the selected experiment; assignment rows remain scoped to the selected participant only.
    exp.status = "active"
    await db.commit()
    return {"experiment_id": experiment_id, "participant_id": participant_id,
        "created_assignments": len(created), "already_assigned_tasks": len(existing_task_ids),
        "task_count": len(tasks), "status": exp.status,
        "message": "Only the selected participant received assignments."}

@router.post("/experiments/clear-all")
async def clear_all_experiments(body: dict, db: AsyncSession = Depends(get_db), admin: User = Depends(admin_user)):
    if body.get("confirmation") != "DELETE ALL EXPERIMENTS":
        raise HTTPException(400, "Explicit confirmation text is required")
    experiment_ids = (await db.scalars(select(Experiment.id))).all()
    if not experiment_ids: return {"deleted_experiments": 0, "message": "No experiments were registered."}
    trace_ids = select(Trace.id).where(Trace.experiment_id.in_(experiment_ids))
    deleted_assignment_count = await db.scalar(select(func.count(Assignment.id)).where(Assignment.experiment_id.in_(experiment_ids))) or 0
    deleted_trace_count = await db.scalar(select(func.count(Trace.id)).where(Trace.experiment_id.in_(experiment_ids))) or 0
    await db.execute(delete(MoralDilemmaSession).where(MoralDilemmaSession.experiment_id.in_(experiment_ids)))
    await db.execute(delete(StudyTaskSession).where(StudyTaskSession.experiment_id.in_(experiment_ids)))
    await db.execute(delete(RubricScore).where(RubricScore.trace_id.in_(trace_ids)))
    await db.execute(delete(Questionnaire).where(Questionnaire.trace_id.in_(trace_ids)))
    await db.execute(delete(Event).where(Event.trace_id.in_(trace_ids)))
    await db.execute(delete(ChatRequest).where(ChatRequest.trace_id.in_(trace_ids)))
    await db.execute(delete(Trace).where(Trace.experiment_id.in_(experiment_ids)))
    await db.execute(delete(Assignment).where(Assignment.experiment_id.in_(experiment_ids)))
    await db.execute(delete(Task).where(Task.experiment_id.in_(experiment_ids)))
    await db.execute(delete(ModelSnapshot).where(ModelSnapshot.experiment_id.in_(experiment_ids)))
    await db.execute(delete(ExperimentConsent).where(ExperimentConsent.experiment_id.in_(experiment_ids)))
    await db.execute(delete(Experiment).where(Experiment.id.in_(experiment_ids)))
    await db.commit()
    return {"deleted_experiments": len(experiment_ids),
        "deleted_assignments": deleted_assignment_count, "deleted_traces": deleted_trace_count,
        "participant_and_scorer_accounts_preserved": True,
        "message": "All experiment definitions and experiment-linked study data were deleted. Participant/scorer accounts were preserved."}

@router.get("/analytics/details")
async def analytics_details(db: AsyncSession = Depends(get_db), admin: User = Depends(admin_user)):
    session_started_raw = await redis_client.get("qoe:network_analytics_started_at")
    try:
        session_started_at = datetime.fromisoformat(session_started_raw) if session_started_raw else None
    except (TypeError, ValueError):
        session_started_at = None

    raw = await db.execute(
        select(ChatRequest, Trace, Assignment)
        .join(Trace, Trace.id == ChatRequest.trace_id)
        .join(Assignment, Assignment.id == Trace.assignment_id)
        .order_by(ChatRequest.started_at.desc()).limit(500)
    )
    rows = [(req, trace, assignment) for req, trace, assignment in raw.all()
            if not session_started_at or (req.started_at and req.started_at >= session_started_at)][:250]
    trace_ids = list({trace.id for _, trace, _ in rows})
    events = (await db.scalars(
        select(Event).where(Event.trace_id.in_(trace_ids)).order_by(Event.occurred_at)
    )).all() if trace_ids else []

    by_request = {}
    word_by_trace = {}
    for event in events:
        payload = event.payload or {}
        if event.request_id:
            by_request.setdefault(event.request_id, []).append(event)
        if event.event_type == "participant_word_arrival_summary":
            word_by_trace.setdefault(event.trace_id, []).append((event.occurred_at, payload))

    request_items = []
    errors = timeouts = completed = in_flight = 0
    total_tokens = total_input = 0
    provider_attempts = provider_failures = provider_timeouts = 0
    primary_provider_failures = fallback_failures = fallback_successes = 0
    output_rates = []
    chunk_rates = []
    provider_ttfts = []
    queue_times = []
    generation_durations = []
    visible_stream_durations = []
    client_ttfts = []
    participant_completion_durations = []
    word_pacing_durations = []
    network_measurements = []

    for req, trace, assignment in rows:
        request_events = by_request.get(req.id, [])
        event_payloads = {event.event_type: event.payload or {} for event in request_events}
        completed_payload = event_payloads.get("request_completed", {})
        first_payload = event_payloads.get("first_output_received", {})
        client_completion_payload = event_payloads.get("participant_stream_completed", {})
        client_metrics = client_completion_payload.get("client_metrics", {})
        admitted_payload = event_payloads.get("inference_admitted", {})
        queued_payload = event_payloads.get("request_queued", {})
        attempts_started = [event.payload or {} for event in request_events
                            if event.event_type == "provider_attempt_started"]
        attempts_failed = [event.payload or {} for event in request_events
                           if event.event_type == "provider_attempt_failed"]
        attempts_succeeded = [event.payload or {} for event in request_events
                              if event.event_type == "provider_attempt_succeeded"]
        fallback_events = [event.payload or {} for event in request_events
                           if event.event_type == "provider_fallback_activated"]
        qdisc_events = [event.payload or {} for event in request_events
                        if event.event_type == "network_qdisc_measurement"]
        network_profile_changes = [event.payload or {} for event in request_events
                                    if event.event_type in {"network_profile_changed_during_stream", "network_profile_changed_during_task"}]
        failed = req.status in {"failed", "error", "cancelled"}
        errors += int(failed)
        in_flight += int(req.status in {"queued", "running"})
        timeouts += int(failed and "timeout" in str(req.error_code or "").lower())
        completed += int(req.status == "completed")
        total_tokens += int(req.output_tokens or 0)
        total_input += int(req.input_tokens or 0)

        provider_attempts += len(attempts_started)
        provider_failures += len(attempts_failed)
        provider_timeouts += sum(1 for item in attempts_failed
                                 if item.get("failure_kind") == "timeout"
                                 or "timeout" in str(item.get("failure_code", "")).lower())
        primary_provider_failures += sum(1 for item in attempts_failed if int(item.get("attempt_index", 1)) == 1)
        fallback_failures += sum(1 for item in attempts_failed if int(item.get("attempt_index", 1)) > 1)
        fallback_successes += sum(1 for item in attempts_succeeded
                                  if int(item.get("attempt_index", 1)) > 1 and fallback_events)

        word = next((event.payload or {} for event in request_events
                     if event.event_type == "participant_word_arrival_summary"), {})
        word_events = word_by_trace.get(trace.id, [])
        later_starts = [other.started_at for other, other_trace, _ in rows
                        if other_trace.id == trace.id and other.id != req.id
                        and other.started_at and req.started_at and other.started_at > req.started_at]
        next_request_start = min(later_starts) if later_starts else None
        if not word:
            for event_at, payload in word_events:
                if (event_at and req.completed_at and event_at >= req.completed_at
                        and (next_request_start is None or event_at < next_request_start)):
                    word = payload

        network_profile = queued_payload.get("network_profile") or (assignment.condition or {}).get("network_profile", {})
        provider_ttft = completed_payload.get("provider_ttft_ms", first_payload.get("provider_ttft_ms"))
        total_first_output = completed_payload.get("total_time_to_first_output_ms",
                                                   first_payload.get("total_time_to_first_output_ms"))
        queue_time = completed_payload.get("api_admission_queue_ms",
                                           admitted_payload.get("api_admission_queue_ms", req.queue_time_ms))
        generation_duration = completed_payload.get("provider_attempt_duration_ms",
                                                       completed_payload.get("generation_duration_ms"))
        visible_stream_duration = completed_payload.get("visible_stream_duration_ms")
        output_rate = completed_payload.get("output_tokens_per_second")
        legacy_ttft = None
        if provider_ttft is None and req.ttft_ms is not None:
            legacy_ttft = float(req.ttft_ms)
        if provider_ttft is not None:
            provider_ttfts.append(float(provider_ttft))
        if queue_time is not None:
            queue_times.append(float(queue_time))
        if generation_duration is not None:
            generation_durations.append(float(generation_duration))
        if visible_stream_duration is not None:
            visible_stream_durations.append(float(visible_stream_duration))
        client_ttft = client_metrics.get("ttft_ms")
        participant_completion = client_metrics.get("presentation_complete_ms")
        word_pacing_duration = client_metrics.get("word_pacing_ms")
        if client_ttft is not None:
            client_ttfts.append(float(client_ttft))
        if participant_completion is not None:
            participant_completion_durations.append(float(participant_completion))
        if word_pacing_duration is not None:
            word_pacing_durations.append(float(word_pacing_duration))
        if output_rate is not None:
            output_rates.append(float(output_rate))
        legacy_output_rate = (round(float(req.output_tokens) / (float(req.e2e_latency_ms) / 1000), 3)
                              if output_rate is None and req.output_tokens and req.e2e_latency_ms
                              and req.e2e_latency_ms > 0 else None)
        chunk_rate = (round(float(req.chunk_count or 0) / (generation_duration / 1000), 3)
                      if generation_duration and generation_duration > 0 and req.chunk_count else None)
        legacy_chunk_rate = (round(float(req.chunk_count or 0) / (float(req.e2e_latency_ms) / 1000), 3)
                             if chunk_rate is None and req.chunk_count and req.e2e_latency_ms
                             and req.e2e_latency_ms > 0 else None)
        if chunk_rate is not None:
            chunk_rates.append(chunk_rate)

        actual_provider = completed_payload.get("provider")
        actual_model = completed_payload.get("model") or req.provider_model
        if not actual_provider and attempts_succeeded:
            actual_provider = attempts_succeeded[-1].get("provider")
        failure_codes = [str(item.get("failure_code")) for item in attempts_failed if item.get("failure_code")]
        qdisc = qdisc_events[-1] if qdisc_events else None
        if qdisc:
            network_measurements.append({
                "request_id": req.id, "trace_id": trace.id,
                "network_profile": network_profile, "qdisc_measurement": qdisc
            })

        request_items.append({
            "request_id": req.id,
            "trace_id": trace.id,
            "started_at": req.started_at.isoformat() if req.started_at else None,
            "status": req.status,
            "qoe_required": bool(req.qoe_required),
            "qoe_score": req.qoe_score,
            "qoe_submitted_at": req.qoe_submitted_at.isoformat() if req.qoe_submitted_at else None,
            "model": actual_model,
            "actual_provider": actual_provider,
            "ttft_ms": provider_ttft if provider_ttft is not None else legacy_ttft,
            "provider_ttft_ms": provider_ttft,
            "legacy_ttft_ms": legacy_ttft,
            "total_time_to_first_output_ms": total_first_output,
            "queue_time_ms": queue_time,
            "total_transmission_time_ms": req.e2e_latency_ms,
            "itd_ms": req.itl_mean_ms,
            "intra_word_delay_ms": network_profile.get("word_delay_ms", word.get("configured_word_delay_ms")),
            "measured_intra_word_gap_ms": word.get("mean_word_arrival_gap_ms"),
            "tokens_per_second": output_rate,
            "legacy_tokens_per_second": legacy_output_rate,
            "provider_attempt_duration_ms": generation_duration,
            "generation_duration_ms": generation_duration,
            "visible_stream_duration_ms": visible_stream_duration,
            "client_ttft_ms": client_ttft,
            "client_network_stream_duration_ms": client_metrics.get("network_stream_duration_ms"),
            "participant_visible_completion_ms": participant_completion,
            "word_pacing_duration_ms": word_pacing_duration,
            "client_mean_inter_event_gap_ms": client_metrics.get("mean_inter_event_gap_ms"),
            "client_stream_event_count": client_metrics.get("stream_event_count"),
            "chunks_per_second": chunk_rate,
            "legacy_chunks_per_second": legacy_chunk_rate,
            "tpot_ms": completed_payload.get("tpot_ms", req.tpot_ms),
            "e2e_latency_ms": req.e2e_latency_ms,
            "output_tokens": req.output_tokens,
            "input_tokens": req.input_tokens,
            "chunk_count": req.chunk_count,
            "response_bytes": req.response_bytes,
            "provider_attempts": len(attempts_started),
            "provider_attempt_failures": len(attempts_failed),
            "provider_failure_codes": failure_codes,
            "fallback_used": bool(fallback_events),
            "fallback_success": bool(fallback_events and any(int(item.get("attempt_index", 1)) > 1
                                                              for item in attempts_succeeded)),
            "llm_config": completed_payload.get("llm_config") or queued_payload.get("llm_config"),
            "llm_config_source": completed_payload.get("llm_config_source") or queued_payload.get("llm_config_source"),
            "provider_parameters_applied": completed_payload.get("provider_parameters_applied") or
                (attempts_succeeded[-1].get("provider_parameters_applied") if attempts_succeeded else None),
            "network_profile": network_profile,
            "network_preparation": queued_payload.get("network_preparation"),
            "network_profile_changes": network_profile_changes,
            "qdisc_measurement": qdisc,
            "error_code": req.error_code,
        })

    n = len(rows)
    terminal_count = completed + errors
    def mean(values, digits=2):
        return round(sum(values) / len(values), digits) if values else None

    provider_labels = [event.payload or {} for event in events if event.event_type == "provider_attempt_started"]
    primary_provider_name = next((item.get("provider") for item in provider_labels
                                  if int(item.get("attempt_index", 1)) == 1), None)
    fallback_provider_name = next((item.get("provider") for item in provider_labels
                                   if int(item.get("attempt_index", 1)) > 1), None)
    provider_metrics = {
        "primary_provider": primary_provider_name,
        "fallback_provider": fallback_provider_name,
        "attempts": provider_attempts,
        "attempt_failures": provider_failures,
        "attempt_failure_rate_pct": round(provider_failures * 100 / provider_attempts, 2) if provider_attempts else 0,
        "provider_timeouts": provider_timeouts,
        "timeout_rate_pct": round(provider_timeouts * 100 / provider_attempts, 2) if provider_attempts else 0,
        "primary_provider_failures": primary_provider_failures,
        "fallback_failures": fallback_failures,
        "fallback_successes": fallback_successes,
    }
    return {
        "request_metrics": request_items,
        "provider_metrics": provider_metrics,
        "llm_metrics": {
            "response_latency_ms_mean": mean([float(x["e2e_latency_ms"]) for x in request_items if x["e2e_latency_ms"] is not None]),
            "ttft_ms_mean": mean(provider_ttfts),
            "legacy_ttft_ms_mean": mean([float(x["legacy_ttft_ms"]) for x in request_items if x["legacy_ttft_ms"] is not None]),
            "queue_time_ms_mean": mean(queue_times),
            "generation_duration_ms_mean": mean(generation_durations),
            "visible_stream_duration_ms_mean": mean(visible_stream_durations),
            "client_ttft_ms_mean": mean(client_ttfts),
            "participant_visible_completion_ms_mean": mean(participant_completion_durations),
            "word_pacing_duration_ms_mean": mean(word_pacing_durations),
            "tokens_per_second_mean": mean(output_rates, 3),
            "chunks_per_second_mean": mean(chunk_rates, 3),
            "error_rate_pct": round(errors * 100 / terminal_count, 2) if terminal_count else 0,
            "timeout_rate_pct": round(timeouts * 100 / terminal_count, 2) if terminal_count else 0,
            "itd_ms_mean": mean([float(x["itd_ms"]) for x in request_items if x["itd_ms"] is not None]),
            "tpot_ms_mean": mean([float(x["tpot_ms"]) for x in request_items if x["tpot_ms"] is not None]),
            "end_to_end_latency_ms_mean": mean([float(x["e2e_latency_ms"]) for x in request_items if x["e2e_latency_ms"] is not None]),
            "throughput_tokens_per_second_mean": mean(output_rates, 3),
            "token_consumption_output": total_tokens,
            "token_consumption_input": total_input,
            "requests": n,
            "completed_requests": completed,
            "failed_requests": errors,
            "in_flight_requests": in_flight,
        },
        "network_measurements": network_measurements,
    }


@router.post("/network/iperf3-probe")
async def iperf3_probe(db: AsyncSession = Depends(get_db), admin: User = Depends(admin_user)):
    configured_host = (settings.iperf3_server_host or "").strip()
    hosts = [configured_host] if configured_host else []
    if configured_host in {"", "host.docker.internal", "localhost", "127.0.0.1"}:
        if "iperf3-server" not in hosts:
            hosts.append("iperf3-server")
    if not hosts:
        hosts = ["iperf3-server"]

    # Do not add a separate synthetic traffic load while a participant owns the shared gateway.
    active_stream = await redis_client.get("qoe:gateway-network-profile")
    if active_stream:
        payload = {
            "probe_status": "skipped",
            "measurement_scope": "skipped_during_participant_stream",
            "reason": "participant_stream_active; iPerf3 traffic is skipped to avoid contaminating that response",
            "server_host": None,
            "measured_at": utcnow().isoformat(),
            "source": "iPerf3 active network probe",
        }
        db.add(Event(trace_id="network_global", event_type="iperf3_network_probe",
                     occurred_at=utcnow(), payload=payload))
        await db.commit()
        return payload

    async def run_iperf(host: str, udp: bool):
        args = ["iperf3", "-c", host, "-p", str(settings.iperf3_server_port), "-t", "1", "-J"]
        if udp:
            args.extend(["-u", "-b", settings.iperf3_udp_bitrate])
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        stdout, _stderr = await asyncio.wait_for(proc.communicate(), timeout=8)
        if proc.returncode != 0:
            raise RuntimeError(f"IPERF3_EXIT_{proc.returncode}")
        return json.loads(stdout.decode("utf-8", "replace"))

    last_error = None
    for host in hosts:
        try:
            tcp_result = await run_iperf(host, udp=False)
            udp_result = await run_iperf(host, udp=True)
            tcp_end = tcp_result.get("end", {})
            udp_end = udp_result.get("end", {})
            tcp_summary = tcp_end.get("sum_received") or tcp_end.get("sum") or tcp_end.get("sum_sent") or {}
            udp_summary = udp_end.get("sum_received") or udp_end.get("sum") or udp_end.get("sum_sent") or {}
            udp_sent = udp_end.get("sum_sent") or {}
            udp_received = udp_end.get("sum_received") or {}

            icmp_rtt_ms = None
            try:
                ping = await asyncio.create_subprocess_exec(
                    "ping", "-c", "1", "-W", "2", host,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                ping_out, _ = await asyncio.wait_for(ping.communicate(), timeout=3)
                match = re.search(rb"time[=<]([0-9.]+)\s*ms", ping_out)
                if match:
                    icmp_rtt_ms = float(match.group(1))
            except Exception:
                pass

            tcp_mbps = round(float(tcp_summary.get("bits_per_second", 0)) / 1_000_000, 4)
            udp_mbps = round(float(udp_summary.get("bits_per_second", 0)) / 1_000_000, 4)
            payload = {
                "probe_status": "ok",
                "measurement_scope": "idle_baseline_probe",
                "source": "iperf3 TCP throughput + UDP jitter/loss active probe",
                "server_host": host,
                "server_port": settings.iperf3_server_port,
                "throughput_scope": "internal_docker_inference_network",
                "throughput_note": "The configured Compose iperf3-server is on the internal Docker inference network. TCP throughput measures that virtual bridge path, not the participant's internet/WAN capacity or the external LLM-provider route.",
                "test_bitrate": settings.iperf3_udp_bitrate,
                "duration_seconds": 1,
                "tcp_throughput_mbps": tcp_mbps,
                "udp_throughput_mbps": udp_mbps,
                "throughput_mbps": tcp_mbps,
                "icmp_rtt_ms": icmp_rtt_ms,
                "delay_measurement": "ICMP round-trip time; one-way delay is not inferred",
                "jitter_ms": udp_received.get("jitter_ms", udp_summary.get("jitter_ms")),
                "packet_loss_pct": udp_received.get("lost_percent", udp_summary.get("lost_percent")),
                "packets_sent": udp_sent.get("packets"),
                "packets_received": udp_received.get("packets"),
                "bytes_sent": udp_sent.get("bytes"),
                "bytes_received": udp_received.get("bytes"),
                "measured_at": utcnow().isoformat(),
                "measurement_note": "One-second TCP throughput test plus one-second UDP jitter/loss test. This idle probe measures the internal Docker inference bridge to the Compose iperf3-server after participant profiles have been reset to baseline; it is not an external WAN/LLM-provider path measurement. Probe traffic is skipped while a participant stream is active to avoid adding load to that response.",
                "network_profile_at_probe": "baseline_idle_probe",
            }
            db.add(Event(trace_id="network_global", event_type="iperf3_network_probe",
                         occurred_at=utcnow(), payload=payload))
            await db.commit()
            return payload
        except Exception as exc:
            last_error = exc
            # Only try the internal Compose server as a fallback for the standard Docker host alias.
            if host != hosts[-1]:
                continue

    if isinstance(last_error, asyncio.TimeoutError):
        error_code = "IPERF3_TIMEOUT"
        status_code = 504
    elif isinstance(last_error, FileNotFoundError):
        error_code = "IPERF3_CLIENT_MISSING"
        status_code = 503
    elif isinstance(last_error, RuntimeError):
        error_code = str(last_error)[:80]
        status_code = 502
    else:
        error_code = f"IPERF3_{type(last_error).__name__.upper()}" if last_error else "IPERF3_NO_TARGET"
        status_code = 502
    payload = {
        "probe_status": "failed",
        "measurement_scope": "idle_baseline_probe",
        "error_code": error_code,
        "server_host": hosts[-1] if hosts else None,
        "measured_at": utcnow().isoformat(),
        "source": "iPerf3 active network probe",
    }
    db.add(Event(trace_id="network_global", event_type="iperf3_network_probe",
                 occurred_at=utcnow(), payload=payload))
    await db.commit()
    raise HTTPException(status_code, f"iPerf3 probe failed: {error_code}")


@router.get("/analytics/network-history")
async def network_history(db: AsyncSession = Depends(get_db), admin: User = Depends(admin_user)):
    session_started_raw = await redis_client.get("qoe:network_analytics_started_at")
    try: session_started_at = datetime.fromisoformat(session_started_raw) if session_started_raw else None
    except (TypeError, ValueError): session_started_at = None
    query = select(Event).where(Event.event_type == "iperf3_network_probe").order_by(Event.occurred_at.desc())
    if session_started_at: query = query.where(Event.occurred_at >= session_started_at)
    rows = (await db.scalars(query.limit(100))).all()
    return [e.payload or {} for e in rows]

@router.get("/export/network.csv")
async def export_network_csv(db: AsyncSession = Depends(get_db), admin: User = Depends(admin_user)):
    rows = (await db.scalars(select(Event).where(Event.event_type == "iperf3_network_probe")
        .order_by(Event.occurred_at))).all()
    buf = io.StringIO(); w = csv.writer(buf)
    fields = ["measured_at","probe_status","measurement_scope","error_code","reason","source","server_host","server_port","test_bitrate",
              "throughput_scope","throughput_note","network_profile_at_probe","tcp_throughput_mbps","udp_throughput_mbps","throughput_mbps","icmp_rtt_ms","jitter_ms","packet_loss_pct",
              "packets_sent","packets_received","bytes_sent","bytes_received","measurement_note"]
    w.writerow(fields)
    for e in rows:
        p = e.payload or {}; w.writerow([p.get(k) for k in fields])
    return Response(buf.getvalue(), media_type="text/csv", headers={"Content-Disposition":"attachment; filename=llm-qoe-network-measurements.csv"})
