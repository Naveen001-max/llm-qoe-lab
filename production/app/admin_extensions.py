import asyncio, csv, hashlib, io, json, os, re
from datetime import datetime, timezone, timedelta
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from sqlalchemy import select, func, delete
from sqlalchemy.ext.asyncio import AsyncSession
from .db import get_db
from .models import (User, Experiment, Task, Assignment, Trace, ChatRequest, Event,
    Questionnaire, RubricScore, ModelSnapshot, ExperimentConsent, MoralDilemmaSession,
    StudyTaskSession, ParticipantExperimentSession, ParticipantNetworkSample,
    PhysicalLanIperf3Batch, uid, utcnow)
from .research_export import (unwrap_physical_lan_batch, merge_physical_lan_batch_sources,
    flatten_physical_lan_batch_tests, profile_from_profile_event,
    PARTICIPANT_NETWORK_EXPORT_FIELDS, build_profile_comparison_rows,
    resolve_physical_batch_session_metadata, normalize_inference_engine_metrics)
from .security import admin_user
from .config import settings
from .protocol import NETWORK_PROFILES
from redis.asyncio import Redis

redis_client = Redis.from_url(settings.redis_url, decode_responses=True)

router = APIRouter(prefix="/api/admin", tags=["admin-extended"])

# RESEARCH_EXPORT_NETWORK_TRACEABILITY_CORRECTIONS_V1
NETWORK_PROFILE_EVENT_TYPES = {
    "network_profile_applied", "response_network_profile_applied", "baseline_only_no_gateway", "network_profile_changed",
    "network_profile_changed_during_stream", "network_profile_changed_during_task",
    "network_profile_change_failed", "network_profile_verification_failed",
    "network_profile_apply_failed", "network_profile_apply_rollback",
    "network_profile_apply_rollback_failed",
}

def _network_profile_event_state(profile_events, fallback_config=None):
    ordered = sorted(profile_events, key=lambda item: item.occurred_at.isoformat() if item.occurred_at else "")
    def payload_of(item):
        return (item.payload or {}) if item is not None else {}
    def configured_from(event):
        payload = payload_of(event)
        value = profile_from_profile_event(event.event_type if event else None, payload)
        return value or None
    configured_event = next((item for item in reversed(ordered) if configured_from(item)), None)
    configured = configured_from(configured_event) if configured_event else None
    if not configured:
        configured = fallback_config if isinstance(fallback_config, dict) else {}
    def ack_of(payload):
        value = payload.get("gateway_reset_ack") or payload.get("gateway_ack") or payload.get("rollback_gateway_ack")
        return value if isinstance(value, dict) else {}
    ack_event = next((item for item in reversed(ordered) if ack_of(payload_of(item)) or
                      "gateway_profile_applied" in payload_of(item) or "network_profile_applied" in payload_of(item)
                          or item.event_type == "response_network_profile_applied"), None)
    ack_payload = payload_of(ack_event)
    latest_ack = ack_of(ack_payload)
    def verification_of(payload):
        value = payload.get("network_profile_verification") or payload.get("profile_verification") or ack_of(payload).get("profile_verification")
        return value if isinstance(value, dict) else {}
    verification_event = next((item for item in reversed(ordered) if verification_of(payload_of(item)) or
                               "gateway_profile_verified" in payload_of(item)), None)
    verification_payload = payload_of(verification_event)
    latest_verification = verification_of(verification_payload)
    applied_event = next((item for item in reversed(ordered) if ack_of(payload_of(item)).get("applied") is True or
                          payload_of(item).get("gateway_profile_applied") is True or
                          payload_of(item).get("network_profile_applied") is True or
                          item.event_type == "response_network_profile_applied"), None)
    applied_payload = payload_of(applied_event)
    applied_ack = ack_of(applied_payload)
    applied_profile = (applied_ack.get("profile") or applied_payload.get("applied_profile") or
                       (applied_payload.get("profile") if applied_event and applied_event.event_type in
                        {"network_profile_applied", "response_network_profile_applied"} else {}) or {})
    gateway_applied = (True if applied_event and applied_event.event_type == "response_network_profile_applied"
        else None if ack_event is None else ack_payload.get("gateway_profile_applied",
        ack_payload.get("network_profile_applied", latest_ack.get("applied"))))
    gateway_verified = None if verification_event is None else verification_payload.get(
        "gateway_profile_verified", latest_verification.get("verified"))
    latest_event = ordered[-1] if ordered else None
    latest_payload = payload_of(latest_event)
    qdisc_source = next((item for item in reversed(ordered) if payload_of(item).get("qdisc_start_snapshot") or
                         ack_of(payload_of(item)).get("qdisc_counters")), None)
    qdisc_payload = payload_of(qdisc_source)
    qdisc_snapshot = qdisc_payload.get("qdisc_start_snapshot") or ack_of(qdisc_payload).get("qdisc_counters")
    previous = (payload_of(configured_event).get("previous_configured_profile") or
                payload_of(configured_event).get("failed_configured_profile") or {}) if configured_event else {}
    return {"configured_profile": configured, "configured_event": configured_event,
        "latest_event": latest_event, "latest_event_payload": latest_payload,
        "latest_ack_event": ack_event, "gateway_ack": latest_ack,
        "gateway_profile_applied": gateway_applied, "latest_applied_event": applied_event,
        "applied_profile": applied_profile, "latest_verification_event": verification_event,
        "verification": latest_verification, "gateway_profile_verified": gateway_verified,
        "previous_configured_profile": previous, "qdisc_start_snapshot": qdisc_snapshot}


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
        raise HTTPException(422, "Experiment name must contain 3â€“240 characters")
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

    lock = redis_client.lock(
        f"qoe:direct-assign:{experiment_id}:{participant_id}",
        timeout=90,
        blocking_timeout=15,
    )
    if not await lock.acquire(blocking=True):
        raise HTTPException(503, "This participant assignment is busy. Retry in a few seconds.")
    try:
        existing = (await db.scalars(select(Assignment).where(Assignment.experiment_id == experiment_id,
            Assignment.participant_id == participant_id).order_by(
                Assignment.attempt_no.desc(), Assignment.assigned_at.desc()))).all()
        latest_by_task = {}
        for row in existing:
            latest_by_task.setdefault(row.task_id, row)
        all_participant_assignments = (await db.scalars(select(Assignment).where(
            Assignment.participant_id == participant_id).order_by(Assignment.sequence_no))).all()
        next_sequence = max([a.sequence_no for a in all_participant_assignments], default=0) + 1
        created = []
        retried = 0
        for task in tasks:
            previous = latest_by_task.get(task.id)
            if previous is not None and previous.status != "expired":
                continue
            if previous is not None:
                # Retain the original experimental condition and sequence for a retry.
                condition = dict(previous.condition or {})
                condition["assignment_method"] = "admin-explicit-participant-retry"
                condition["retry_of_assignment_id"] = previous.id
                sequence_no = previous.sequence_no
                condition_order = previous.condition_order
                attempt_no = previous.attempt_no + 1
                retried += 1
            else:
                condition = {"model_arm": "llm", "network_profile": dict(NETWORK_PROFILES[0]),
                    "assignment_method": "admin-explicit-participant", "assigned_by": admin.id}
                sequence_no = next_sequence
                condition_order = next_sequence
                attempt_no = 1
                next_sequence += 1
            assignment = Assignment(experiment_id=experiment_id, task_id=task.id,
                participant_id=participant_id, sequence_no=sequence_no, condition_order=condition_order,
                condition=condition, status="assigned", attempt_no=attempt_no)
            db.add(assignment); created.append(assignment)
        # Activate the selected experiment; assignment rows remain scoped to the selected participant only.
        exp.status = "active"
        await db.commit()
        already_assigned = sum(
            1 for task in tasks
            if task.id in latest_by_task and latest_by_task[task.id].status != "expired"
        )
        return {"experiment_id": experiment_id, "participant_id": participant_id,
            "created_assignments": len(created), "retried_assignments": retried,
            "already_assigned_tasks": already_assigned,
            "task_count": len(tasks), "status": exp.status,
            "message": (
                f"Assigned {len(created)} task attempt(s), including {retried} retry/retries, to the selected participant."
                if created else "No new assignments were needed; the participant already has the latest task attempts."
            )}
    except Exception:
        await db.rollback()
        raise
    finally:
        try:
            await lock.release()
        except Exception:
            pass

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
    client_network_stream_durations = []
    total_first_output_durations = []
    configured_word_delays = []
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
        rendering_payload = event_payloads.get("participant_rendering_summary", {})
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
                                    if event.event_type == "network_profile_changed_during_stream"]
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
        client_ttft = client_metrics.get("ttft_ms", rendering_payload.get("client_chat_ttft_ms"))
        client_network_stream_duration = client_metrics.get("network_stream_duration_ms")
        participant_completion = client_metrics.get("presentation_complete_ms", client_completion_payload.get("client_chat_e2e_ms"))
        word_pacing_duration = client_metrics.get("word_pacing_ms")
        if word_pacing_duration is None and participant_completion is not None and client_network_stream_duration is not None:
            word_pacing_duration = max(0.0, float(participant_completion) - float(client_network_stream_duration))
        configured_word_delay = network_profile.get("word_delay_ms")
        if client_ttft is not None:
            client_ttfts.append(float(client_ttft))
        if client_network_stream_duration is not None:
            client_network_stream_durations.append(float(client_network_stream_duration))
        if total_first_output is not None:
            total_first_output_durations.append(float(total_first_output))
        if configured_word_delay is not None:
            configured_word_delays.append(float(configured_word_delay))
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
            "client_network_stream_duration_ms": client_network_stream_duration,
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
            "client_network_stream_duration_ms_mean": mean(client_network_stream_durations),
            "total_time_to_first_output_ms_mean": mean(total_first_output_durations),
            "configured_word_delay_ms_mean": mean(configured_word_delays),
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




@router.get("/network/participant-samples")
async def participant_network_samples(db: AsyncSession = Depends(get_db), admin: User = Depends(admin_user)):
    """Return recent, participant-attributed Windows interface measurements."""
    result = await db.execute(
        select(ParticipantNetworkSample, User.participant_code, Experiment.name, Task.task_code)
        .join(User, User.id == ParticipantNetworkSample.participant_id)
        .join(Experiment, Experiment.id == ParticipantNetworkSample.experiment_id)
        .outerjoin(Assignment, Assignment.id == ParticipantNetworkSample.assignment_id)
        .outerjoin(Task, Task.id == Assignment.task_id)
        .order_by(ParticipantNetworkSample.sampled_at.desc())
        .limit(250)
    )
    items = []
    for sample, participant_code, experiment_name, task_code in result.all():
        items.append({
            "sample_id": sample.id,
            "session_id": sample.session_id,
            "participant_code": participant_code,
            "experiment_id": sample.experiment_id,
            "experiment_name": experiment_name,
            "assignment_id": sample.assignment_id,
            "task_code": task_code,
            "trace_id": sample.trace_id,
            "request_id": sample.request_id,
            "source": sample.source,
            "sampled_at": sample.sampled_at.isoformat(),
            "received_at": sample.received_at.isoformat(),
            "payload": sample.payload or {},
        })
    return {"count": len(items), "items": items}


@router.post("/network/iperf3-probe")
async def iperf3_probe(db: AsyncSession = Depends(get_db), admin: User = Depends(admin_user)):
    configured_host = (settings.iperf3_server_host or "").strip()
    # This is an optional internal-Docker diagnostic only. It is never a
    # substitute for the HP -> ASUS physical-Ethernet experiment measurements.
    if not settings.enable_internal_iperf3_probe or not configured_host:
        payload = {
            "probe_status": "disabled",
            "measurement_scope": "internal_docker_inference_network",
            "reason": "internal_probe_not_explicitly_enabled_or_no_host_configured",
            "server_host": configured_host or None,
            "source": "internal Docker iPerf3 diagnostic; excluded from physical-LAN research measurements",
            "measured_at": utcnow().isoformat(),
        }
        db.add(Event(trace_id="network_global", event_type="iperf3_network_probe",
                     occurred_at=utcnow(), payload=payload))
        await db.commit()
        return payload
    hosts = [configured_host]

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


@router.get("/export/participant-network.csv")
async def export_participant_network_csv(db: AsyncSession = Depends(get_db), admin: User = Depends(admin_user)):
    from io import StringIO
    result = await db.execute(
        select(ParticipantNetworkSample, User.participant_code, Experiment.name, Task.task_code)
        .join(User, User.id == ParticipantNetworkSample.participant_id)
        .join(Experiment, Experiment.id == ParticipantNetworkSample.experiment_id)
        .outerjoin(Assignment, Assignment.id == ParticipantNetworkSample.assignment_id)
        .outerjoin(Task, Task.id == Assignment.task_id)
        .order_by(ParticipantNetworkSample.sampled_at)
    )
    sample_rows = result.all()
    participant_sessions = (await db.scalars(select(ParticipantExperimentSession))).all()
    session_status_by_id = {item.id: (item.status or "unknown") for item in participant_sessions}
    sample_trace_ids = {sample.trace_id for sample, *_ in sample_rows if sample.trace_id}
    sample_events = (await db.scalars(select(Event).where(
        Event.trace_id.in_(sample_trace_ids), Event.event_type.in_(NETWORK_PROFILE_EVENT_TYPES)
    ).order_by(Event.occurred_at))).all() if sample_trace_ids else []
    sample_events_by_trace = {}
    for _event in sample_events:
        sample_events_by_trace.setdefault(_event.trace_id, []).append(_event)
    fields = list(PARTICIPANT_NETWORK_EXPORT_FIELDS)
    output = StringIO()
    writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for sample, participant_code, experiment_name, task_code in sample_rows:
        payload = sample.payload or {}
        interface = payload.get("interface") or {}
        nic = interface.get("primary_interface") or {}
        wifi = interface.get("wifi") or {}
        icmp = payload.get("icmp_burst") or payload.get("icmp") or {}
        platform_context = payload.get("platform_context") or {}
        _sample_clock = payload.get("clock_sync") or {}
        _sample_offset_ms = _sample_clock.get("offset_ms_server_minus_client")
        _sample_server_time = (sample.sampled_at + timedelta(milliseconds=float(_sample_offset_ms))
            if sample.sampled_at and _sample_offset_ms is not None else None)
        _eligible_events = [e for e in sample_events_by_trace.get(sample.trace_id, [])
            if e.occurred_at and _sample_server_time and e.occurred_at <= _sample_server_time]
        _sample_state = _network_profile_event_state(_eligible_events,
            fallback_config=platform_context.get("configured_network_profile") or {})
        configured = _sample_state["configured_profile"] or (platform_context.get("configured_network_profile") or {})
        profile_event = _sample_state["latest_event_payload"] or (platform_context.get("gateway_profile_event_payload") or {})
        if _sample_state["configured_profile"] and _sample_state["configured_profile"].get("name"):
            configured = _sample_state["configured_profile"]
        gateway_ack = _sample_state["gateway_ack"] or (profile_event.get("gateway_ack") or {})
        verification = _sample_state["verification"] or gateway_ack.get("profile_verification") or profile_event.get("network_profile_verification") or {}
        applied_profile = (_sample_state["applied_profile"] if _sample_state["latest_applied_event"] else (gateway_ack.get("profile") or {}) if gateway_ack.get("applied") is True else {})
        baseline_tests = (payload.get("active_tests") or {}).get("iperf3") or {}
        baseline_tcp_up = baseline_tests.get("tcp_upload") or baseline_tests.get("tcp") or {}
        baseline_tcp_down = baseline_tests.get("tcp_download") or {}
        baseline_udp = baseline_tests.get("udp") or {}
        end_tests = (payload.get("active_tests_near_end") or {}).get("iperf3") or {}
        end_tcp_up = end_tests.get("tcp_upload") or {}
        end_tcp_down = end_tests.get("tcp_download") or {}
        end_udp = end_tests.get("udp") or {}
        physical_batches = payload.get("physical_lan_iperf3_samples") or []
        latest_batch = unwrap_physical_lan_batch(physical_batches[-1]) if physical_batches else {}
        latest_tests = {row.get("test_name"): row for row in flatten_physical_lan_batch_tests(latest_batch)}
        latest_tcp_up = latest_tests.get("tcp_upload") or {}
        latest_tcp_down = latest_tests.get("tcp_download") or {}
        latest_udp = latest_tests.get("udp") or {}
        latest_profile = latest_batch.get("profile_application") or {}
        unique_batch_ids = {unwrap_physical_lan_batch(item).get("batch_id")
            for item in physical_batches if unwrap_physical_lan_batch(item).get("batch_id")}
        writer.writerow({
            "sample_id": sample.id, "agent_sample_id": sample.agent_sample_id or (sample.payload or {}).get("agent_sample_id"),
            "participant_session_status": session_status_by_id.get(sample.session_id, "unknown"),
            "participant_session_finalized": session_status_by_id.get(sample.session_id) not in (None, "unknown", "active"),
            "session_id": sample.session_id,
            "participant_code": participant_code,
            "experiment_id": sample.experiment_id, "experiment_name": experiment_name,
            "assignment_id": sample.assignment_id, "task_code": task_code,
            "trace_id": sample.trace_id, "request_id": sample.request_id,
            "agent_version": payload.get("agent_version"),
            "operating_system": payload.get("operating_system"),
            "sample_interval_seconds": payload.get("sample_interval_seconds"),
            "interface_count": interface.get("interface_count"),
            "active_interfaces_json": json.dumps(interface.get("active_interfaces") or [], ensure_ascii=False, default=str),
            "interface_snapshot_json": json.dumps(interface, ensure_ascii=False, default=str),
            "primary_interface_is_up": nic.get("is_up"),
            "primary_interface_link_speed_reported": nic.get("link_speed_reported"),
            "primary_interface_mtu": nic.get("mtu"),
            "primary_interface_bytes_sent_delta": nic.get("bytes_sent_delta"),
            "primary_interface_bytes_received_delta": nic.get("bytes_received_delta"),
            "primary_interface_measurement_source": interface.get("measurement_source"),
            "wifi_diagnostics_json": json.dumps(wifi, ensure_ascii=False, default=str),
            "icmp_burst_json": json.dumps(payload.get("icmp_burst") or {}, ensure_ascii=False, default=str),
            "icmp_burst_age_seconds": payload.get("icmp_burst_age_seconds"),
            "active_tests_json": json.dumps(payload.get("active_tests") or {}, ensure_ascii=False, default=str),
            "active_tests_near_end_json": json.dumps(payload.get("active_tests_near_end") or {}, ensure_ascii=False, default=str),
            "sampled_at_utc": sample.sampled_at.isoformat() if sample.sampled_at else None,
            "received_at_utc": sample.received_at.isoformat() if sample.received_at else None,
            "client_monotonic_ms": payload.get("client_monotonic_ms"),
            "clock_offset_ms_server_minus_client": _sample_clock.get("offset_ms_server_minus_client"),
            "clock_uncertainty_ms": _sample_clock.get("uncertainty_ms"),
            "clock_sync_source": _sample_clock.get("source"),
            "adapter_name": nic.get("name"), "interface_type": nic.get("interface_type"),
            "hardware_interface": nic.get("hardware_interface"),
            "link_speed_mbps": nic.get("link_speed_mbps"),
            "rx_traffic_rate_mbps": nic.get("rx_traffic_rate_mbps"),
            "tx_traffic_rate_mbps": nic.get("tx_traffic_rate_mbps"),
            "bytes_received_total": nic.get("bytes_received_total"),
            "bytes_sent_total": nic.get("bytes_sent_total"),
            "packets_received": nic.get("packets_received"), "packets_sent": nic.get("packets_sent"),
            "errors_in": nic.get("errors_in"), "errors_out": nic.get("errors_out"),
            "drops_in": nic.get("drops_in"), "drops_out": nic.get("drops_out"),
            "configured_latency_ms": configured.get("latency_ms"),
            "configured_jitter_ms": configured.get("jitter_ms"),
            "configured_packet_loss_pct": configured.get("loss_pct"),
            "configured_bandwidth_mbps": configured.get("bandwidth_mbps"),
            "configured_word_delay_ms": configured.get("word_delay_ms"),
            "configured_profile_name": configured.get("name"),
            "configured_dynamic_profile": configured.get("dynamic_profile"),
            "configured_dynamic_stage": configured.get("dynamic_stage"),
            "configured_profile_json": json.dumps(configured, ensure_ascii=False, default=str) if configured else None,
            "gateway_profile_event_type": (_sample_state["latest_event"].event_type if _sample_state["latest_event"] else platform_context.get("gateway_profile_event_type")),
            "gateway_profile_event_at_utc": (_sample_state["latest_event"].occurred_at.isoformat() if _sample_state["latest_event"] and _sample_state["latest_event"].occurred_at else platform_context.get("gateway_profile_event_at")),
            "gateway_profile_applied": _sample_state["gateway_profile_applied"] if _sample_state["latest_ack_event"] else profile_event.get("gateway_profile_applied", profile_event.get("network_profile_applied", gateway_ack.get("applied"))),
            "gateway_profile_verified": _sample_state["gateway_profile_verified"] if _sample_state["latest_verification_event"] else profile_event.get("gateway_profile_verified", verification.get("verified")),
            "applied_latency_ms": applied_profile.get("latency_ms"),
            "applied_jitter_ms": applied_profile.get("jitter_ms"),
            "applied_packet_loss_pct": applied_profile.get("loss_pct"),
            "applied_bandwidth_mbps": applied_profile.get("bandwidth_mbps"),
            "gateway_profile_verification_json": json.dumps(verification, ensure_ascii=False, default=str),
            "gateway_ack_json": json.dumps(gateway_ack, ensure_ascii=False, default=str) if gateway_ack else None,
            "applied_profile_json": json.dumps(applied_profile, ensure_ascii=False, default=str) if applied_profile else None,
            "active_network_profile_json": json.dumps(platform_context.get("active_network_profile") or configured, ensure_ascii=False, default=str),
            "previous_configured_profile_json": json.dumps(_sample_state["previous_configured_profile"], ensure_ascii=False, default=str)
                if _sample_state["previous_configured_profile"] else None,
            "network_mode": profile_event.get("network_mode"),
            "applied_immediately": profile_event.get("applied_immediately"),
            "will_apply_on_next_response": profile_event.get("will_apply_on_next_response"),
            "dynamic_stage": profile_event.get("stage", configured.get("dynamic_stage")),
            "elapsed_seconds": profile_event.get("elapsed_seconds"),
            "automatic": profile_event.get("automatic"),
            "word_delay_semantics": profile_event.get("word_delay_semantics"),
            "qdisc_start_snapshot_json": json.dumps(_sample_state["qdisc_start_snapshot"] or profile_event.get("qdisc_start_snapshot") or gateway_ack.get("qdisc_counters"), ensure_ascii=False, default=str)
                if (_sample_state["qdisc_start_snapshot"] or profile_event.get("qdisc_start_snapshot") or gateway_ack.get("qdisc_counters")) else None,
            "icmp_target_host": icmp.get("target_host"),
            "icmp_probes_sent": icmp.get("probes_sent"), "icmp_probes_received": icmp.get("probes_received"),
            "icmp_rtt_mean_ms": icmp.get("rtt_mean_ms", icmp.get("rtt_ms")),
            "icmp_rtt_min_ms": icmp.get("rtt_min_ms"), "icmp_rtt_max_ms": icmp.get("rtt_max_ms"),
            "icmp_rtt_stddev_ms": icmp.get("rtt_stddev_ms"),
            "icmp_mean_abs_consecutive_rtt_delta_ms": icmp.get("mean_abs_consecutive_rtt_delta_ms"),
            "icmp_packet_loss_pct": icmp.get("packet_loss_pct"),
            "tcp_upload_baseline_mbps": baseline_tcp_up.get("throughput_mbps"),
            "tcp_download_baseline_mbps": baseline_tcp_down.get("throughput_mbps"),
            "udp_jitter_baseline_ms": baseline_udp.get("jitter_ms"),
            "udp_packet_loss_baseline_pct": baseline_udp.get("packet_loss_pct"),
            "udp_throughput_baseline_mbps": baseline_udp.get("throughput_mbps"),
            "tcp_upload_near_end_mbps": end_tcp_up.get("throughput_mbps"),
            "tcp_download_near_end_mbps": end_tcp_down.get("throughput_mbps"),
            "udp_jitter_near_end_ms": end_udp.get("jitter_ms"),
            "udp_packet_loss_near_end_pct": end_udp.get("packet_loss_pct"),
            "udp_throughput_near_end_mbps": end_udp.get("throughput_mbps"),
            "physical_lan_batch_observation_count": len(physical_batches),
            "physical_lan_unique_batch_count": len(unique_batch_ids),
            "physical_lan_latest_batch_id": latest_batch.get("batch_id"),
            "physical_lan_latest_phase": latest_batch.get("phase"),
            "physical_lan_latest_profile_name": latest_profile.get("profile_name"),
            "physical_lan_latest_profile_applied_at_utc": latest_profile.get("profile_applied_at_utc"),
            "physical_lan_latest_configured_latency_ms": latest_profile.get("latency_ms"),
            "physical_lan_latest_configured_jitter_ms": latest_profile.get("jitter_ms"),
            "physical_lan_latest_configured_packet_loss_pct": latest_profile.get("loss_pct"),
            "physical_lan_latest_configured_bandwidth_mbps": latest_profile.get("bandwidth_mbps"),
            "physical_lan_tcp_upload_receiver_mbps": latest_tcp_up.get("receiver_throughput_mbps"),
            "physical_lan_tcp_download_receiver_mbps": latest_tcp_down.get("receiver_throughput_mbps"),
            "physical_lan_udp_receiver_mbps": latest_udp.get("receiver_throughput_mbps"),
            "physical_lan_udp_jitter_ms": latest_udp.get("jitter_ms"),
            "physical_lan_udp_packet_loss_pct": latest_udp.get("packet_loss_pct"),
            "physical_lan_udp_packets_sent": latest_udp.get("packets_sent"),
            "physical_lan_udp_packets_received": latest_udp.get("packets_received"),
            "physical_lan_iperf3_json": json.dumps(physical_batches, ensure_ascii=False, default=str),
            "sample_source": sample.source,
            "payload_json": json.dumps(payload, ensure_ascii=False, default=str),
        })
    return Response(output.getvalue(), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="participant-network-measurements.csv"'})


@router.get("/export/physical-lan-iperf3.csv")
async def export_physical_lan_iperf3_csv(db: AsyncSession = Depends(get_db), admin: User = Depends(admin_user)):
    """Export one row per deduplicated physical-LAN iPerf3 batch/test.

    The dedicated table is reconciled with raw participant sample payloads so
    batches remain exportable when dedicated persistence was incomplete.
    """
    from io import StringIO
    db_rows = (await db.execute(
        select(PhysicalLanIperf3Batch, User.participant_code)
        .join(User, User.id == PhysicalLanIperf3Batch.participant_id)
        .order_by(PhysicalLanIperf3Batch.measured_at, PhysicalLanIperf3Batch.received_at)
    )).all()
    sample_rows = (await db.execute(
        select(ParticipantNetworkSample, User.participant_code)
        .join(User, User.id == ParticipantNetworkSample.participant_id)
        .order_by(ParticipantNetworkSample.sampled_at)
    )).all()
    records = merge_physical_lan_batch_sources(db_rows, sample_rows)
    batch_session_ids = {record.get("session_id") for record in records if record.get("session_id")}
    batch_sessions = (await db.scalars(select(ParticipantExperimentSession).where(
        ParticipantExperimentSession.id.in_(batch_session_ids)
    ))).all() if batch_session_ids else []
    users = (await db.scalars(select(User))).all()
    records = resolve_physical_batch_session_metadata(records, batch_sessions,
        {user.id: user.participant_code or "STAFF" for user in users})
    fields = [
        "batch_record_id", "batch_id", "session_id", "experiment_id", "assignment_id",
        "original_session_metadata_resolved", "participant_code",
        "phase", "batch_started_at_utc", "batch_finished_at_utc", "test_name",
        "test_started_at_utc", "test_finished_at_utc", "attribution_status",
        "attributed_profile", "profile_at_test_start", "profile_at_test_end",
        "profile_applied_at_utc", "configured_latency_ms", "configured_jitter_ms",
        "configured_packet_loss_pct", "configured_bandwidth_mbps", "profile_transition_id",
        "measurement_direction", "test_traffic_direction", "receiver_side", "reverse_mode",
        "udp_target_mbps", "throughput_mbps",
        "receiver_throughput_mbps", "sender_throughput_mbps", "jitter_ms", "packet_loss_pct",
        "packets_sent", "packets_received", "bytes_sent", "bytes_received",
        "execution_status", "available", "physical_interface_mac", "persistence_status",
        "dedicated_db_persisted", "dedicated_db_record_count", "dedicated_db_session_ids_json",
        "batch_record_ids_json", "sample_observation_count", "sample_receipt_session_ids_json",
        "sample_session_mismatch_observation_count", "session_attribution_source", "session_scope_count",
        "sample_receipt_timestamps_json", "test_result_json", "batch_payload_json"
    ]
    output = StringIO()
    writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for record in records:
        profile = record.get("profile_application") or {}
        for test in flatten_physical_lan_batch_tests(record):
            writer.writerow({
                "batch_record_id": record.get("batch_record_id") or "recovered-from-sample-payload",
                "batch_id": record.get("batch_id"), "session_id": record.get("session_id"),
                "experiment_id": record.get("experiment_id"), "assignment_id": record.get("assignment_id"),
                "original_session_metadata_resolved": record.get("original_session_metadata_resolved", False),
                "participant_code": record.get("participant_code"),
                "phase": record.get("phase"), "batch_started_at_utc": record.get("batch_started_at_utc"),
                "batch_finished_at_utc": record.get("batch_finished_at_utc"),
                "test_name": test.get("test_name"), "test_started_at_utc": test.get("test_started_at_utc"),
                "test_finished_at_utc": test.get("test_finished_at_utc"),
                "attribution_status": test.get("attribution_status"),
                "attributed_profile": test.get("attributed_profile"),
                "profile_at_test_start": test.get("profile_at_test_start"),
                "profile_at_test_end": test.get("profile_at_test_end"),
                "profile_applied_at_utc": profile.get("profile_applied_at_utc") or profile.get("profile_verified_at_utc"),
                "configured_latency_ms": profile.get("latency_ms"), "configured_jitter_ms": profile.get("jitter_ms"),
                "configured_packet_loss_pct": profile.get("loss_pct"), "configured_bandwidth_mbps": profile.get("bandwidth_mbps"),
                "profile_transition_id": test.get("profile_transition_id"),
                "measurement_direction": record.get("measurement_direction"),
                "test_traffic_direction": test.get("traffic_direction"),
                "receiver_side": test.get("receiver_side"), "reverse_mode": test.get("reverse_mode"),
                "udp_target_mbps": test.get("udp_target_mbps"),
                "throughput_mbps": test.get("throughput_mbps"),
                "receiver_throughput_mbps": test.get("receiver_throughput_mbps"),
                "sender_throughput_mbps": test.get("sender_throughput_mbps"),
                "jitter_ms": test.get("jitter_ms"), "packet_loss_pct": test.get("packet_loss_pct"),
                "packets_sent": test.get("packets_sent"), "packets_received": test.get("packets_received"),
                "bytes_sent": test.get("bytes_sent"), "bytes_received": test.get("bytes_received"),
                "execution_status": test.get("execution_status"), "available": test.get("available"),
                "physical_interface_mac": record.get("physical_interface_mac"),
                "persistence_status": record.get("persistence_status"),
                "dedicated_db_persisted": record.get("dedicated_db_persisted"),
                "dedicated_db_record_count": record.get("dedicated_db_record_count"),
                "dedicated_db_session_ids_json": json.dumps(record.get("dedicated_db_session_ids") or []),
                "batch_record_ids_json": json.dumps(record.get("batch_record_ids") or []),
                "sample_observation_count": record.get("sample_observation_count"),
                "sample_receipt_session_ids_json": json.dumps(record.get("sample_receipt_session_ids") or []),
                "sample_session_mismatch_observation_count": record.get("sample_session_mismatch_observation_count"),
                "session_attribution_source": record.get("session_attribution_source"),
                "session_scope_count": record.get("session_scope_count"),
                "sample_receipt_timestamps_json": json.dumps(record.get("sample_receipt_timestamps") or []),
                "test_result_json": json.dumps(test.get("test_result_json") or {}, ensure_ascii=False, default=str),
                "batch_payload_json": json.dumps(record.get("raw_payload") or {}, ensure_ascii=False, default=str),
            })
    return Response(output.getvalue(), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="physical-lan-iperf3-measurements.csv"'})


@router.get("/export/profile-vs-measured.csv")
async def export_profile_vs_measured_csv(db: AsyncSession = Depends(get_db), admin: User = Depends(admin_user)):
    """Export the same configured-versus-measured profile summary as the XLSX sheet."""
    history_rows = []
    assignments = (await db.scalars(select(Assignment))).all()
    for assignment in assignments:
        profile = (assignment.condition or {}).get("network_profile") or {}
        if profile.get("name"):
            history_rows.append({
                "configured_profile_name": profile.get("name"),
                "configured_latency_ms": profile.get("latency_ms"),
                "configured_jitter_ms": profile.get("jitter_ms"),
                "configured_packet_loss_pct": profile.get("loss_pct"),
                "configured_bandwidth_mbps": profile.get("bandwidth_mbps"),
            })
    profile_events = (await db.scalars(select(Event).where(
        Event.event_type.in_(NETWORK_PROFILE_EVENT_TYPES)
    ).order_by(Event.occurred_at))).all()
    for event in profile_events:
        profile = profile_from_profile_event(event.event_type, event.payload or {})
        if profile.get("name"):
            history_rows.append({
                "configured_profile_name": profile.get("name"),
                "configured_latency_ms": profile.get("latency_ms"),
                "configured_jitter_ms": profile.get("jitter_ms"),
                "configured_packet_loss_pct": profile.get("loss_pct"),
                "configured_bandwidth_mbps": profile.get("bandwidth_mbps"),
            })
    db_rows = (await db.execute(
        select(PhysicalLanIperf3Batch, User.participant_code)
        .join(User, User.id == PhysicalLanIperf3Batch.participant_id)
    )).all()
    sample_rows = (await db.execute(
        select(ParticipantNetworkSample, User.participant_code)
        .join(User, User.id == ParticipantNetworkSample.participant_id)
    )).all()
    physical_records = merge_physical_lan_batch_sources(db_rows, sample_rows)
    batch_session_ids = {record.get("session_id") for record in physical_records if record.get("session_id")}
    batch_sessions = (await db.scalars(select(ParticipantExperimentSession).where(
        ParticipantExperimentSession.id.in_(batch_session_ids)
    ))).all() if batch_session_ids else []
    users = (await db.scalars(select(User))).all()
    physical_records = resolve_physical_batch_session_metadata(physical_records, batch_sessions,
        {user.id: user.participant_code or "STAFF" for user in users})
    comparison_rows = build_profile_comparison_rows(history_rows, physical_records, sample_rows)
    fields = [
        "profile_name", "configured_latency_ms", "configured_jitter_ms",
        "configured_packet_loss_pct", "configured_bandwidth_mbps",
        "valid_iperf3_test_count", "transition_overlap_test_count",
        "tcp_upload_sample_count", "tcp_upload_median_receiver_mbps",
        "tcp_download_sample_count", "tcp_download_median_receiver_mbps",
        "udp_sample_count", "udp_median_receiver_mbps", "udp_median_jitter_ms",
        "udp_median_packet_loss_pct", "icmp_rtt_sample_count", "icmp_rtt_median_ms",
        "icmp_rtt_mean_ms", "icmp_packet_loss_sample_count",
        "icmp_packet_loss_median_pct", "comparison_interpretation"
    ]
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(comparison_rows)
    return Response(output.getvalue(), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="profile-vs-measured-results.csv"'})


async def _load_request_export_context(db: AsyncSession):
    requests = (await db.scalars(select(ChatRequest).order_by(ChatRequest.started_at))).all()
    request_ids = [request.id for request in requests]
    traces = (await db.scalars(select(Trace))).all()
    snapshots = (await db.scalars(select(ModelSnapshot))).all()
    assignments = (await db.scalars(select(Assignment))).all()
    users = (await db.scalars(select(User))).all()
    events = (await db.scalars(select(Event).where(Event.request_id.in_(request_ids)).order_by(Event.occurred_at))).all() if request_ids else []
    events_by_request = {}
    for event in events:
        events_by_request.setdefault(event.request_id, []).append(event)
    return (requests, {item.id: item for item in traces},
            {(item.experiment_id, item.arm): item for item in snapshots},
            {item.id: item for item in assignments},
            {item.id: item.participant_code or "STAFF" for item in users}, events_by_request)


@router.get("/export/inference-engine-metrics.csv")
async def export_inference_engine_metrics_csv(db: AsyncSession = Depends(get_db), admin: User = Depends(admin_user)):
    """Export only server-native inference metrics; no API/browser timing fields."""
    (requests, traces_by_id, snapshots_by_experiment_arm, assignments_by_id,
     participant_codes, events_by_request) = await _load_request_export_context(db)
    fields = [
        "request_id", "trace_id", "participant_code", "provider", "inference_engine",
        "engine_version", "model_id", "model_revision", "provider_response_id",
        "network_profile_name", "configured_latency_ms", "configured_jitter_ms",
        "configured_packet_loss_pct", "configured_bandwidth_mbps", "metrics_available",
        "metrics_source", "metrics_unavailable_reason", "engine_ttft_ms",
        "engine_queue_time_ms", "engine_generation_time_ms",
        "engine_mean_itl_ms", "engine_mean_inter_token_delay_ms", "engine_tokens_per_second",
        "engine_scheduled_to_last_token_ms", "engine_queue_to_last_token_ms",
        "prompt_tokens", "completion_tokens", "total_tokens", "per_token_itl_series_available",
        "per_token_itl_series_unavailable_reason", "engine_wall_clock_timestamps_available",
        "engine_wall_clock_timestamp_unavailable_reason", "raw_engine_metrics_json", "metric_semantics_json"
    ]
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for request in requests:
        request_events = events_by_request.get(request.id, [])
        completed = next(((event.payload or {}) for event in reversed(request_events)
                          if event.event_type == "request_completed"), {})
        engine = completed.get("inference_engine_metrics") or {}
        if not engine:
            engine = normalize_inference_engine_metrics(
                None, provider=completed.get("provider") or request.provider,
                model=completed.get("model") or request.provider_model,
                usage={"prompt_tokens": request.input_tokens, "completion_tokens": request.output_tokens},
                response_id=completed.get("provider_response_id"),
            )
            engine["source"] = "not_collected_pre_patch"
            engine["engine_name"] = "vLLM" if (completed.get("provider") or request.provider or "").lower() == "vllm" else None
            engine["unavailable_reason"] = (
                "Not collected in this historical request before server-native per-request metrics were enabled; "
                "cannot be reconstructed from API/browser timings."
            )
        trace = traces_by_id.get(request.trace_id)
        snapshot = snapshots_by_experiment_arm.get((trace.experiment_id, trace.model_arm)) if trace else None
        profile_event = next((event for event in reversed(request_events)
                              if event.event_type == "response_network_profile_applied"), None)
        profile = ((profile_event.payload or {}).get("profile") or {}) if profile_event else {}
        if not profile and trace and trace.assignment_id:
            assignment = assignments_by_id.get(trace.assignment_id)
            profile = ((assignment.condition or {}).get("network_profile") or {}) if assignment else {}
        writer.writerow({
            "request_id": request.id, "trace_id": request.trace_id,
            "participant_code": participant_codes.get(request.participant_id, "UNKNOWN"),
            "provider": completed.get("provider") or (snapshot.provider if snapshot else request.provider),
            "inference_engine": engine.get("engine_name") or (snapshot.provider if snapshot else request.provider),
            "engine_version": snapshot.engine_version if snapshot else None,
            "model_id": completed.get("model") or request.provider_model,
            "model_revision": snapshot.revision if snapshot else None,
            "provider_response_id": completed.get("provider_response_id") or engine.get("provider_response_id"),
            "network_profile_name": profile.get("name"),
            "configured_latency_ms": profile.get("latency_ms"),
            "configured_jitter_ms": profile.get("jitter_ms"),
            "configured_packet_loss_pct": profile.get("loss_pct"),
            "configured_bandwidth_mbps": profile.get("bandwidth_mbps"),
            "metrics_available": engine.get("available", False), "metrics_source": engine.get("source"),
            "metrics_unavailable_reason": engine.get("unavailable_reason"),
            "engine_ttft_ms": engine.get("time_to_first_token_ms"),
            "engine_queue_time_ms": engine.get("queue_time_ms"),
            "engine_generation_time_ms": engine.get("generation_time_ms"),
            "engine_mean_itl_ms": engine.get("mean_itl_ms"),
            "engine_mean_inter_token_delay_ms": engine.get("mean_inter_token_delay_ms"),
            "engine_tokens_per_second": engine.get("tokens_per_second"),
            "engine_scheduled_to_last_token_ms": engine.get("scheduled_to_last_token_ms"),
            "engine_queue_to_last_token_ms": engine.get("queue_to_last_token_ms"),
            "prompt_tokens": engine.get("prompt_tokens"), "completion_tokens": engine.get("completion_tokens"),
            "total_tokens": engine.get("total_tokens"),
            "per_token_itl_series_available": engine.get("per_token_inter_token_delay_series_available", False),
            "per_token_itl_series_unavailable_reason": engine.get("per_token_timing_unavailable_reason"),
            "engine_wall_clock_timestamps_available": engine.get("engine_wall_clock_timestamps_available", False),
            "engine_wall_clock_timestamp_unavailable_reason": engine.get("engine_wall_clock_timestamp_unavailable_reason"),
            "raw_engine_metrics_json": json.dumps(engine.get("raw_metrics"), ensure_ascii=False, default=str),
            "metric_semantics_json": json.dumps(engine.get("semantics"), ensure_ascii=False, default=str),
        })
    return Response(output.getvalue(), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="inference-engine-metrics.csv"'})


@router.get("/export/application-transport-metrics.csv")
async def export_application_transport_metrics_csv(db: AsyncSession = Depends(get_db), admin: User = Depends(admin_user)):
    """Export API-observed stream/transport metrics separately from vLLM timings."""
    (requests, traces_by_id, snapshots_by_experiment_arm, assignments_by_id,
     participant_codes, events_by_request) = await _load_request_export_context(db)
    fields = [
        "request_id", "trace_id", "participant_code", "provider", "model", "request_status",
        "network_profile_name", "network_profile_applied_at_utc", "api_request_recorded_at_utc",
        "api_first_content_received_at_utc", "api_provider_request_sent_at_utc",
        "api_provider_final_usage_received_at_utc", "api_stream_completed_at_utc",
        "api_observed_provider_ttft_ms", "api_observed_total_time_to_first_output_ms",
        "api_admission_queue_ms", "api_provider_attempt_duration_ms", "api_visible_stream_duration_ms",
        "api_e2e_duration_ms", "api_stream_chunk_count", "provider_sse_content_delta_event_count",
        "api_response_bytes", "api_response_chars", "api_finish_reason",
        "application_transport_metrics_json", "provider_stream_diagnostic_json"
    ]
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for request in requests:
        request_events = events_by_request.get(request.id, [])
        completed = next(((event.payload or {}) for event in reversed(request_events)
                          if event.event_type == "request_completed"), {})
        first = next(((event.payload or {}) for event in reversed(request_events)
                      if event.event_type == "first_output_received"), {})
        app_metrics = completed.get("application_transport_metrics") or {}
        provider_diag = completed.get("provider_stream_diagnostic") or {}
        profile_event = next((event for event in reversed(request_events)
                              if event.event_type == "response_network_profile_applied"), None)
        profile = ((profile_event.payload or {}).get("profile") or {}) if profile_event else {}
        trace = traces_by_id.get(request.trace_id)
        if not profile and trace and trace.assignment_id:
            assignment = assignments_by_id.get(trace.assignment_id)
            profile = ((assignment.condition or {}).get("network_profile") or {}) if assignment else {}
        provider_delta_count = provider_diag.get("content_delta_events")
        if provider_delta_count is None:
            provider_delta_count = request.chunk_count
        writer.writerow({
            "request_id": request.id, "trace_id": request.trace_id,
            "participant_code": participant_codes.get(request.participant_id, "UNKNOWN"),
            "provider": completed.get("provider") or request.provider,
            "model": completed.get("model") or request.provider_model,
            "request_status": request.status, "network_profile_name": profile.get("name"),
            "network_profile_applied_at_utc": profile_event.occurred_at.isoformat()
                if profile_event and profile_event.occurred_at else None,
            "api_request_recorded_at_utc": request.started_at.isoformat() if request.started_at else None,
            "api_first_content_received_at_utc": request.first_token_at.isoformat() if request.first_token_at else None,
            "api_provider_request_sent_at_utc": app_metrics.get("api_provider_request_sent_at_utc"),
            "api_provider_final_usage_received_at_utc": app_metrics.get("api_provider_final_usage_received_at_utc"),
            "api_stream_completed_at_utc": app_metrics.get("api_stream_completed_at_utc")
                or (request.completed_at.isoformat() if request.completed_at else None),
            "api_observed_provider_ttft_ms": completed.get("provider_ttft_ms", first.get("provider_ttft_ms")),
            "api_observed_total_time_to_first_output_ms": completed.get("total_time_to_first_output_ms", first.get("total_time_to_first_output_ms")),
            "api_admission_queue_ms": completed.get("api_admission_queue_ms", request.queue_time_ms),
            "api_provider_attempt_duration_ms": completed.get("provider_attempt_duration_ms", completed.get("generation_duration_ms")),
            "api_visible_stream_duration_ms": completed.get("visible_stream_duration_ms"),
            "api_e2e_duration_ms": request.e2e_latency_ms, "api_stream_chunk_count": request.chunk_count,
            "provider_sse_content_delta_event_count": provider_delta_count,
            "api_response_bytes": request.response_bytes, "api_response_chars": request.response_chars,
            "api_finish_reason": request.finish_reason,
            "application_transport_metrics_json": json.dumps(app_metrics, ensure_ascii=False, default=str),
            "provider_stream_diagnostic_json": json.dumps(provider_diag, ensure_ascii=False, default=str),
        })
    return Response(output.getvalue(), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="application-transport-metrics.csv"'})


@router.get("/export/participant/{participant_code}.xlsx")
async def export_participant_research_workbook(
        participant_code: str,
        db: AsyncSession = Depends(get_db),
        admin: User = Depends(admin_user)):
    """Export one participant workbook with exactly one consolidated data sheet per experiment."""
    from io import BytesIO
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter

    participant = await db.scalar(select(User).where(
        User.participant_code == participant_code, User.role == "participant"))
    if participant is None:
        raise HTTPException(404, "Participant code not found")

    assignments = (await db.scalars(select(Assignment).where(
        Assignment.participant_id == participant.id).order_by(Assignment.assigned_at))).all()
    traces = (await db.scalars(select(Trace).where(
        Trace.participant_id == participant.id).order_by(Trace.started_at))).all()
    trace_ids = [x.id for x in traces]
    trace_to_experiment = {x.id: x.experiment_id for x in traces}
    assignment_to_experiment = {x.id: x.experiment_id for x in assignments}
    experiment_ids = set(assignment_to_experiment.values()) | set(trace_to_experiment.values())

    network_samples = (await db.scalars(select(ParticipantNetworkSample).where(
        ParticipantNetworkSample.participant_id == participant.id
    ).order_by(ParticipantNetworkSample.sampled_at))).all()
    experiment_ids.update(x.experiment_id for x in network_samples)

    consents = (await db.scalars(select(ExperimentConsent).where(
        ExperimentConsent.participant_id == participant.id))).all()
    experiment_ids.update(x.experiment_id for x in consents)

    experiments = (await db.scalars(select(Experiment).where(
        Experiment.id.in_(experiment_ids)).order_by(Experiment.created_at))).all() if experiment_ids else []
    experiments_by_id = {x.id: x for x in experiments}
    tasks = (await db.scalars(select(Task).where(
        Task.experiment_id.in_(experiment_ids)))).all() if experiment_ids else []
    tasks_by_id = {x.id: x for x in tasks}
    assignments_by_id = {x.id: x for x in assignments}
    traces_by_id = {x.id: x for x in traces}

    requests = (await db.scalars(select(ChatRequest).where(
        ChatRequest.participant_id == participant.id).order_by(ChatRequest.started_at))).all()
    events = (await db.scalars(select(Event).where(
        Event.trace_id.in_(trace_ids)).order_by(Event.occurred_at))).all() if trace_ids else []
    questionnaires = (await db.scalars(select(Questionnaire).where(
        Questionnaire.participant_id == participant.id).order_by(Questionnaire.submitted_at))).all()
    rubric_scores = (await db.scalars(select(RubricScore).where(
        RubricScore.trace_id.in_(trace_ids)).order_by(RubricScore.created_at))).all() if trace_ids else []
    snapshots = (await db.scalars(select(ModelSnapshot).where(
        ModelSnapshot.experiment_id.in_(experiment_ids)))).all() if experiment_ids else []
    study_sessions = (await db.scalars(select(StudyTaskSession).where(
        StudyTaskSession.participant_id == participant.id))).all()
    moral_sessions = (await db.scalars(select(MoralDilemmaSession).where(
        MoralDilemmaSession.participant_id == participant.id))).all()
    participant_sessions = (await db.scalars(select(ParticipantExperimentSession).where(
        ParticipantExperimentSession.participant_id == participant.id))).all()

    consent_by_experiment = {x.experiment_id: x for x in consents}
    study_by_trace = {x.trace_id: x for x in study_sessions}
    moral_by_trace = {x.trace_id: x for x in moral_sessions}
    participant_sessions_by_experiment = {}
    for participant_session in participant_sessions:
        participant_sessions_by_experiment.setdefault(participant_session.experiment_id, []).append(participant_session)
    for session_rows in participant_sessions_by_experiment.values():
        session_rows.sort(key=lambda item: (item.attempt_no, item.started_at))

    def iso(value):
        return value.isoformat() if value is not None and hasattr(value, "isoformat") else value

    def json_value(value):
        return json.dumps(value, ensure_ascii=False, default=lambda x: x.isoformat() if hasattr(x, "isoformat") else str(x)) if value is not None else None

    def source_record(obj, exclude=()):
        excluded = set(exclude)
        return {column.name: getattr(obj, column.name) for column in obj.__table__.columns
                if column.name not in excluded}

    def add_text_chunks(exp_id, record_type, base_id, text_value, field_name, **keys):
        if not text_value:
            return
        text_value = str(text_value)
        chunk_size = 30000
        if len(text_value) <= chunk_size and record_type != "task_instruction_chunk":
            return
        chunks = [text_value[i:i + chunk_size] for i in range(0, len(text_value), chunk_size)]
        row_key_names = {"assignment_id", "task_id", "task_code", "task_title", "trace_id", "request_id"}
        row_keys = {key: value for key, value in keys.items() if key in row_key_names}
        payload_keys = {key: value for key, value in keys.items() if key not in row_key_names}
        for chunk_index, chunk in enumerate(chunks, 1):
            add(exp_id, make_row(
                record_type, f"{base_id}:chunk:{chunk_index}", exp_id,
                prompt=chunk, payload={"text_field": field_name, "chunk_index": chunk_index,
                         "chunk_count": len(chunks), **payload_keys}, **row_keys,
            ))

    headers = [
        "record_type", "record_id", "experiment_id", "experiment_name",
        "participant_user_id", "participant_code", "assignment_id", "task_id",
        "task_code", "task_title", "trace_id", "request_id", "occurred_at_utc",
        "status", "provider_model", "prompt_text", "response_text", "ttft_ms",
        "itl_mean_ms", "tpot_ms", "queue_time_ms", "server_e2e_latency_ms",
        "input_tokens", "output_tokens", "chunk_count", "response_bytes",
        "response_chars", "qoe_score_1_to_5", "instrument", "answers_json",
        "payload_json", "source_record_json",
        "configured_latency_ms", "configured_jitter_ms", "configured_packet_loss_pct",
        "configured_bandwidth_mbps", "configured_word_delay_ms", "configured_profile_name",
        "configured_dynamic_profile", "configured_dynamic_stage", "configured_profile_json",
        "gateway_profile_event_type", "gateway_profile_event_at_utc",
        "gateway_profile_applied", "gateway_profile_verified",
        "applied_latency_ms", "applied_jitter_ms", "applied_packet_loss_pct",
        "applied_bandwidth_mbps", "gateway_profile_verification_json", "gateway_qdisc_measurement_json",
        "gateway_ack_json", "applied_profile_json", "previous_configured_profile_json",
        "network_mode", "applied_immediately", "will_apply_on_next_response",
        "dynamic_stage", "elapsed_seconds", "automatic", "word_delay_semantics", "qdisc_start_snapshot_json",
        "participant_adapter_name", "participant_interface_type", "participant_link_speed_mbps",
        "participant_rx_traffic_rate_mbps", "participant_tx_traffic_rate_mbps",
        "participant_wifi_signal_percent", "participant_wifi_channel", "participant_wifi_frequency_band",
        "participant_icmp_rtt_mean_ms", "participant_icmp_rtt_stddev_ms",
        "participant_icmp_mean_abs_rtt_delta_ms", "participant_icmp_packet_loss_pct",
        "participant_icmp_probes_sent", "participant_icmp_probes_received",
        "participant_tcp_upload_mbps", "participant_tcp_download_mbps",
        "participant_udp_jitter_ms", "participant_udp_packet_loss_pct", "participant_udp_throughput_mbps",
        "participant_tcp_upload_near_end_mbps", "participant_tcp_download_near_end_mbps",
        "participant_udp_jitter_near_end_ms", "participant_udp_packet_loss_near_end_pct",
        "participant_udp_throughput_near_end_mbps",
    ]

    def make_row(record_type, record_id, exp_id, occurred_at=None, assignment_id=None,
                 task_id=None, task_code=None, task_title=None, trace_id=None,
                 request_id=None, status=None, provider_model=None, prompt=None,
                 response=None, ttft=None, itd=None, tpot=None, queue=None,
                 e2e=None, input_tokens=None, output_tokens=None, chunk_count=None,
                 response_bytes=None, response_chars=None, qoe_score=None,
                 instrument=None, answers=None, payload=None, source=None, network_fields=None):
        exp = experiments_by_id.get(exp_id)
        return [
            record_type, record_id, exp_id, getattr(exp, "name", None),
            participant.id, participant.participant_code, assignment_id, task_id,
            task_code, task_title, trace_id, request_id, iso(occurred_at), status,
            provider_model, prompt, response, ttft, itd, tpot, queue, e2e,
            input_tokens, output_tokens, chunk_count, response_bytes, response_chars,
            qoe_score, instrument, json_value(answers), json_value(payload),
            json_value(source) if source is not None else None,
        ] + [((network_fields or {}).get(key)) for key in headers[32:]]

    def profile_columns(configured=None, ack=None, verification=None, qdisc=None,
                        event_payload=None, event_type=None, event_at=None):
        configured = configured if isinstance(configured, dict) else {}
        ack = ack or {}
        event_payload = event_payload or {}
        verification = verification or event_payload.get("network_profile_verification") or ack.get("profile_verification") or {}
        applied = (event_payload.get("last_applied_profile") or {}) if "last_applied_profile" in event_payload else (ack.get("profile") or event_payload.get("applied_profile") or {})
        previous = event_payload.get("previous_configured_profile") or event_payload.get("failed_configured_profile") or {}
        return {
            "configured_word_delay_ms": configured.get("word_delay_ms"),
            "configured_profile_name": configured.get("name"),
            "configured_dynamic_profile": configured.get("dynamic_profile"),
            "configured_dynamic_stage": configured.get("dynamic_stage"),
            "configured_profile_json": json_value(configured) if configured else None,
            "gateway_profile_event_type": event_type,
            "gateway_profile_event_at_utc": iso(event_at),
            "gateway_ack_json": json_value(ack) if ack else None,
            "applied_profile_json": json_value(applied) if applied else None,
            "previous_configured_profile_json": json_value(previous) if previous else None,
            "network_mode": event_payload.get("network_mode"),
            "applied_immediately": event_payload.get("applied_immediately"),
            "will_apply_on_next_response": event_payload.get("will_apply_on_next_response"),
            "dynamic_stage": event_payload.get("stage", configured.get("dynamic_stage")),
            "elapsed_seconds": event_payload.get("elapsed_seconds"),
            "automatic": event_payload.get("automatic"),
            "word_delay_semantics": event_payload.get("word_delay_semantics"),
            "qdisc_start_snapshot_json": json_value(event_payload.get("qdisc_start_snapshot") or ack.get("qdisc_counters"))
                if (event_payload.get("qdisc_start_snapshot") or ack.get("qdisc_counters")) else None,
            "configured_latency_ms": configured.get("latency_ms"),
            "configured_jitter_ms": configured.get("jitter_ms"),
            "configured_packet_loss_pct": configured.get("loss_pct"),
            "configured_bandwidth_mbps": configured.get("bandwidth_mbps"),
            "gateway_profile_applied": event_payload.get("gateway_profile_applied", ack.get("applied")),
            "gateway_profile_verified": event_payload.get("gateway_profile_verified", verification.get("verified")),
            "applied_latency_ms": applied.get("latency_ms"),
            "applied_jitter_ms": applied.get("jitter_ms"),
            "applied_packet_loss_pct": applied.get("loss_pct"),
            "applied_bandwidth_mbps": applied.get("bandwidth_mbps"),
            "gateway_profile_verification_json": json_value(verification) if verification else None,
            "gateway_qdisc_measurement_json": json_value(qdisc) if qdisc else None,
        }

    rows_by_experiment = {exp_id: [] for exp_id in experiment_ids}
    counts_by_experiment = {exp_id: {} for exp_id in experiment_ids}

    def add(exp_id, row):
        if exp_id not in rows_by_experiment:
            return
        rows_by_experiment[exp_id].append(row)
        counts_by_experiment[exp_id][row[0]] = counts_by_experiment[exp_id].get(row[0], 0) + 1

    for exp in experiments:
        add(exp.id, make_row("experiment", exp.id, exp.id, occurred_at=exp.created_at,
            status=exp.status,
            prompt=(exp.instructions_prompt or "")[:30000],
            payload={"description": exp.description, "instruction_filename": exp.instruction_filename,
                     "instruction_sha256": exp.instruction_sha256, "protocol_version": exp.protocol_version,
                     "seed": exp.seed},
            source=source_record(exp, exclude={"instructions_prompt", "ethics_approved",
                "ethics_approval_ref", "ethics_approved_at", "ethics_approved_by"})))
        add_text_chunks(exp.id, "experiment_instruction_chunk", exp.id,
                        exp.instructions_prompt, "instructions_prompt",
                        instruction_filename=exp.instruction_filename,
                        instruction_sha256=exp.instruction_sha256)

    for task in tasks:
        add(task.experiment_id, make_row("task", task.id, task.experiment_id,
            task_id=task.id, task_code=task.task_code, task_title=task.title,
            status="active" if task.active else "inactive", prompt=task.prompt,
            payload={"rubric": task.rubric, "network_profile": task.network_profile,
                     "model_arm": task.model_arm, "task_order": task.task_order,
                     "asset_filename": task.asset_filename, "asset_sha256": task.asset_sha256},
            source=source_record(task, exclude={"prompt", "instructions", "rubric", "network_profile"})))
        add_text_chunks(task.experiment_id, "task_instruction_chunk", task.id,
                        task.instructions, "instructions", task_id=task.id, task_code=task.task_code)

    for assignment in assignments:
        task = tasks_by_id.get(assignment.task_id)
        add(assignment.experiment_id, make_row("assignment", assignment.id, assignment.experiment_id,
            occurred_at=assignment.assigned_at, assignment_id=assignment.id,
            task_id=assignment.task_id, task_code=getattr(task, "task_code", None),
            task_title=getattr(task, "title", None), status=assignment.status,
            payload={"sequence_no": assignment.sequence_no, "condition_order": assignment.condition_order,
                     "condition": assignment.condition, "started_at": iso(assignment.started_at),
                     "completed_at": iso(assignment.completed_at)}, source=source_record(assignment),
            network_fields=profile_columns((assignment.condition or {}).get("network_profile") or {})))

    for trace in traces:
        task = tasks_by_id.get(trace.task_id)
        add(trace.experiment_id, make_row("trace", trace.id, trace.experiment_id,
            occurred_at=trace.started_at, assignment_id=trace.assignment_id,
            task_id=trace.task_id, task_code=getattr(task, "task_code", None),
            task_title=getattr(task, "title", None), trace_id=trace.id,
            status="recorded", payload=trace.client_metadata, source=source_record(trace)))

    for request_row in requests:
        trace = traces_by_id.get(request_row.trace_id)
        exp_id = trace.experiment_id if trace else None
        if not exp_id:
            continue
        assignment = assignments_by_id.get(trace.assignment_id) if trace else None
        task = tasks_by_id.get(trace.task_id) if trace else None
        trace_profile_events = [e for e in events if e.trace_id == trace.id and e.event_type in (
            "network_profile_applied", "network_profile_changed", "network_profile_changed_during_stream",
            "network_profile_changed_during_task", "network_profile_change_failed", "network_profile_verification_failed",
            "network_profile_apply_failed", "network_profile_apply_rollback",
            "network_profile_apply_rollback_failed", "baseline_only_no_gateway") and
            (e.occurred_at <= request_row.started_at or e.request_id == request_row.id)]
        _fallback_configured = ((assignment.condition or {}).get("network_profile", {}) if assignment else {})
        _profile_state = _network_profile_event_state(trace_profile_events, fallback_config=_fallback_configured)
        latest_profile_event = _profile_state["latest_event"]
        profile_event_payload = dict(_profile_state["latest_event_payload"])
        profile_event_payload["last_applied_profile"] = _profile_state["applied_profile"]
        profile_event_payload["gateway_profile_applied"] = _profile_state["gateway_profile_applied"]
        profile_event_payload["gateway_profile_verified"] = _profile_state["gateway_profile_verified"]
        profile_event_payload["network_profile_verification"] = _profile_state["verification"]
        profile_event_payload["qdisc_start_snapshot"] = _profile_state["qdisc_start_snapshot"]
        configured_profile = _profile_state["configured_profile"]
        gateway_ack = _profile_state["gateway_ack"]
        request_qdisc_event = next((e for e in reversed(events) if e.request_id == request_row.id and
                                    e.event_type in ("network_qdisc_measurement", "network_qdisc_measurement_unavailable")), None)
        request_network_fields = profile_columns(configured_profile, gateway_ack,
            _profile_state["verification"], request_qdisc_event.payload if request_qdisc_event else None,
            event_payload=profile_event_payload,
            event_type=latest_profile_event.event_type if latest_profile_event else None,
            event_at=latest_profile_event.occurred_at if latest_profile_event else None)
        if "network_profile_applied" in profile_event_payload:
            request_network_fields["gateway_profile_applied"] = profile_event_payload.get("network_profile_applied")
        if "gateway_profile_verified" in profile_event_payload:
            request_network_fields["gateway_profile_verified"] = profile_event_payload.get("gateway_profile_verified")
        add(exp_id, make_row("chat_request", request_row.id, exp_id,
            occurred_at=request_row.started_at, assignment_id=getattr(assignment, "id", None),
            task_id=getattr(task, "id", None), task_code=getattr(task, "task_code", None),
            task_title=getattr(task, "title", None), trace_id=request_row.trace_id,
            request_id=request_row.id, status=request_row.status,
            provider_model=request_row.provider_model,
            prompt=(request_row.prompt or "")[:30000],
            response=(request_row.response_text or "")[:30000], ttft=request_row.ttft_ms,
            itd=request_row.itl_mean_ms, tpot=request_row.tpot_ms,
            queue=request_row.queue_time_ms, e2e=request_row.e2e_latency_ms,
            input_tokens=request_row.input_tokens, output_tokens=request_row.output_tokens,
            chunk_count=request_row.chunk_count, response_bytes=request_row.response_bytes,
            response_chars=request_row.response_chars, qoe_score=request_row.qoe_score,
            payload={"finish_reason": request_row.finish_reason, "qoe_required": request_row.qoe_required,
                     "qoe_submitted_at": iso(request_row.qoe_submitted_at),
                     "first_token_at": iso(request_row.first_token_at),
                     "completed_at": iso(request_row.completed_at), "error_code": request_row.error_code},
            source=source_record(request_row, exclude={"prompt", "response_text"}),
            network_fields=request_network_fields))
        add_text_chunks(exp_id, "request_prompt_chunk", request_row.id,
                        request_row.prompt, "prompt", trace_id=request_row.trace_id,
                        request_id=request_row.id)
        add_text_chunks(exp_id, "request_response_chunk", request_row.id,
                        request_row.response_text, "response_text", trace_id=request_row.trace_id,
                        request_id=request_row.id)

    for event in events:
        trace = traces_by_id.get(event.trace_id)
        exp_id = trace.experiment_id if trace else None
        if not exp_id:
            continue
        task = tasks_by_id.get(trace.task_id)
        event_payload = event.payload or {}
        event_configured = (event_payload.get("new_configured_profile") or event_payload.get("configured_network_profile")
                            or event_payload.get("network_profile") or event_payload.get("configured_profile")
                            or event_payload.get("requested_profile") or event_payload.get("profile") or {})
        event_ack = event_payload.get("gateway_ack") or event_payload.get("rollback_gateway_ack") or {}
        event_network_fields = profile_columns(event_configured, event_ack,
            event_payload.get("network_profile_verification"), event_payload if event.event_type.startswith("network_qdisc_measurement") else None,
            event_payload=event_payload, event_type=event.event_type, event_at=event.occurred_at)
        if "network_profile_applied" in event_payload:
            event_network_fields["gateway_profile_applied"] = event_payload.get("network_profile_applied")
        if "gateway_profile_verified" in event_payload:
            event_network_fields["gateway_profile_verified"] = event_payload.get("gateway_profile_verified")
        add(exp_id, make_row("event", event.id, exp_id, occurred_at=event.occurred_at,
            assignment_id=trace.assignment_id, task_id=trace.task_id,
            task_code=getattr(task, "task_code", None), task_title=getattr(task, "title", None),
            trace_id=event.trace_id, request_id=event.request_id,
            payload=event.payload, source=source_record(event, exclude={"payload"}),
            network_fields=event_network_fields))

    for questionnaire in questionnaires:
        trace = traces_by_id.get(questionnaire.trace_id)
        exp_id = trace.experiment_id if trace else None
        if not exp_id:
            continue
        add(exp_id, make_row("questionnaire", questionnaire.id, exp_id,
            occurred_at=questionnaire.submitted_at, assignment_id=trace.assignment_id,
            task_id=trace.task_id, trace_id=questionnaire.trace_id,
            instrument=questionnaire.instrument, answers=questionnaire.answers,
            qoe_score=questionnaire.score, source=source_record(questionnaire, exclude={"answers"})))

    for score in rubric_scores:
        trace = traces_by_id.get(score.trace_id)
        exp_id = trace.experiment_id if trace else None
        if not exp_id:
            continue
        scorer = await db.get(User, score.scorer_id)
        add(exp_id, make_row("rubric_score", score.id, exp_id,
            occurred_at=score.created_at, assignment_id=trace.assignment_id,
            task_id=trace.task_id, trace_id=score.trace_id,
            qoe_score=score.total_score,
            payload={"criterion_scores": score.criterion_scores, "blinded": score.blinded,
                     "scorer_user_id": score.scorer_id,
                     "scorer_code": scorer.participant_code if scorer else "STAFF"},
            source=source_record(score, exclude={"criterion_scores"})))

    for snapshot in snapshots:
        add(snapshot.experiment_id, make_row("model_snapshot", snapshot.id, snapshot.experiment_id,
            occurred_at=snapshot.frozen_at, provider_model=f"{snapshot.provider}/{snapshot.model_id}",
            payload={"arm": snapshot.arm, "repository": snapshot.repository,
                     "revision": snapshot.revision, "engine_version": snapshot.engine_version,
                     "config": snapshot.config, "config_sha256": snapshot.config_sha256,
                     "frozen_by_user_id": snapshot.frozen_by, "frozen_at": iso(snapshot.frozen_at)},
            source=source_record(snapshot, exclude={"config"})))

    for consent in consents:
        add(consent.experiment_id, make_row("experiment_consent", consent.id, consent.experiment_id,
            occurred_at=consent.accepted_at, payload={"consent_version": consent.consent_version},
            source=source_record(consent)))

    for staged in study_sessions:
        trace = traces_by_id.get(staged.trace_id)
        exp_id = staged.experiment_id
        transcript_json = json_value(staged.transcript)
        transcript_inline = staged.transcript if len(transcript_json or "") <= 30000 else None
        add(exp_id, make_row("study_task_session", staged.id, exp_id,
            occurred_at=staged.started_at, assignment_id=staged.assignment_id,
            task_id=trace.task_id if trace else None, trace_id=staged.trace_id,
            status=staged.status, payload={"task_version": staged.task_version,
                "task_source_sha256": staged.task_source_sha256, "active_stage": staged.active_stage,
                "transcript": transcript_inline, "transcript_chunked": transcript_inline is None,
                "final_reflection_requested": staged.final_reflection_requested,
                "completed_at": iso(staged.completed_at)},
            source=source_record(staged, exclude={"transcript"})))
        if transcript_inline is None:
            add_text_chunks(exp_id, "study_task_transcript_chunk", staged.id,
                            transcript_json, "transcript_json", trace_id=staged.trace_id)

    for moral in moral_sessions:
        trace = traces_by_id.get(moral.trace_id)
        transcript_json = json_value(moral.transcript)
        transcript_inline = moral.transcript if len(transcript_json or "") <= 30000 else None
        add(moral.experiment_id, make_row("moral_dilemma_session", moral.id, moral.experiment_id,
            occurred_at=moral.started_at, assignment_id=moral.assignment_id,
            task_id=trace.task_id if trace else None, trace_id=moral.trace_id,
            status=moral.status, payload={"task_version": moral.task_version,
                "task_source_sha256": moral.task_source_sha256, "active_stage": moral.active_stage,
                "transcript": transcript_inline, "transcript_chunked": transcript_inline is None,
                "final_reflection_requested": moral.final_reflection_requested,
                "completed_at": iso(moral.completed_at)},
            source=source_record(moral, exclude={"transcript"})))
        if transcript_inline is None:
            add_text_chunks(moral.experiment_id, "moral_dilemma_transcript_chunk", moral.id,
                            transcript_json, "transcript_json", trace_id=moral.trace_id)

    for session in participant_sessions:
        add(session.experiment_id, make_row("participant_experiment_session", session.id, session.experiment_id,
            occurred_at=session.started_at, assignment_id=session.active_assignment_id,
            trace_id=session.active_trace_id, request_id=session.active_request_id,
            status=session.status, payload={"started_at": iso(session.started_at),
                "expires_at": iso(session.expires_at), "agent_paired_at": iso(session.agent_paired_at),
                "agent_last_seen_at": iso(session.agent_last_seen_at)},
            source=source_record(session, exclude={"pairing_code_hash"})))

    for sample in network_samples:
        sample_payload = sample.payload or {}
        interface = sample_payload.get("interface") or {}
        nic = interface.get("primary_interface") or {}
        wifi = interface.get("wifi") or {}
        icmp = sample_payload.get("icmp_burst") or sample_payload.get("icmp") or {}
        baseline = (sample_payload.get("active_tests") or {}).get("iperf3") or {}
        baseline_up = baseline.get("tcp_upload") or baseline.get("tcp") or {}
        baseline_down = baseline.get("tcp_download") or {}
        baseline_udp = baseline.get("udp") or {}
        platform_context = sample_payload.get("platform_context") or {}
        _sample_clock = sample_payload.get("clock_sync") or {}
        _sample_offset_ms = _sample_clock.get("offset_ms_server_minus_client")
        _sample_server_time = (sample.sampled_at + timedelta(milliseconds=float(_sample_offset_ms))
            if sample.sampled_at and _sample_offset_ms is not None else None)
        _sample_events = [e for e in events if sample.trace_id and e.trace_id == sample.trace_id
            and e.event_type in NETWORK_PROFILE_EVENT_TYPES and e.occurred_at and _sample_server_time
            and e.occurred_at <= _sample_server_time]
        _sample_state = _network_profile_event_state(_sample_events,
            fallback_config=platform_context.get("configured_network_profile") or {})
        sample_event = dict(_sample_state["latest_event_payload"] or (platform_context.get("gateway_profile_event_payload") or {}))
        sample_event["last_applied_profile"] = _sample_state["applied_profile"]
        sample_event["gateway_profile_applied"] = _sample_state["gateway_profile_applied"]
        sample_event["gateway_profile_verified"] = _sample_state["gateway_profile_verified"]
        sample_event["network_profile_verification"] = _sample_state["verification"]
        sample_event["qdisc_start_snapshot"] = _sample_state["qdisc_start_snapshot"]
        sample_ack = _sample_state["gateway_ack"] or (sample_event.get("gateway_ack") or {})
        sample_configured = _sample_state["configured_profile"] or (platform_context.get("configured_network_profile") or {})
        sample_verification = _sample_state["verification"] or sample_ack.get("profile_verification") or sample_event.get("network_profile_verification") or {}
        _sample_latest = _sample_state["latest_event"]
        sample_network_fields = profile_columns(sample_configured, sample_ack, sample_verification,
            event_payload=sample_event,
            event_type=_sample_latest.event_type if _sample_latest else platform_context.get("gateway_profile_event_type"),
            event_at=_sample_latest.occurred_at if _sample_latest else platform_context.get("gateway_profile_event_at"))
        if "network_profile_applied" in sample_event:
            sample_network_fields["gateway_profile_applied"] = sample_event.get("network_profile_applied")
        if "gateway_profile_verified" in sample_event:
            sample_network_fields["gateway_profile_verified"] = sample_event.get("gateway_profile_verified")
        sample_network_fields.update({
            "participant_adapter_name": nic.get("name"),
            "participant_interface_type": nic.get("interface_type"),
            "participant_link_speed_mbps": nic.get("link_speed_mbps"),
            "participant_rx_traffic_rate_mbps": nic.get("rx_traffic_rate_mbps"),
            "participant_tx_traffic_rate_mbps": nic.get("tx_traffic_rate_mbps"),
            "participant_wifi_signal_percent": wifi.get("signal_percent"),
            "participant_wifi_channel": wifi.get("channel"),
            "participant_wifi_frequency_band": wifi.get("frequency_band"),
            "participant_icmp_rtt_mean_ms": icmp.get("rtt_mean_ms", icmp.get("rtt_ms")),
            "participant_icmp_rtt_stddev_ms": icmp.get("rtt_stddev_ms"),
            "participant_icmp_mean_abs_rtt_delta_ms": icmp.get("mean_abs_consecutive_rtt_delta_ms"),
            "participant_icmp_packet_loss_pct": icmp.get("packet_loss_pct"),
            "participant_icmp_probes_sent": icmp.get("probes_sent"),
            "participant_icmp_probes_received": icmp.get("probes_received"),
            "participant_tcp_upload_mbps": baseline_up.get("throughput_mbps"),
            "participant_tcp_download_mbps": baseline_down.get("throughput_mbps"),
            "participant_udp_jitter_ms": baseline_udp.get("jitter_ms"),
            "participant_udp_packet_loss_pct": baseline_udp.get("packet_loss_pct"),
            "participant_udp_throughput_mbps": baseline_udp.get("throughput_mbps"),
            "participant_tcp_upload_near_end_mbps": ((sample_payload.get("active_tests_near_end") or {}).get("iperf3") or {}).get("tcp_upload", {}).get("throughput_mbps"),
            "participant_tcp_download_near_end_mbps": ((sample_payload.get("active_tests_near_end") or {}).get("iperf3") or {}).get("tcp_download", {}).get("throughput_mbps"),
            "participant_udp_jitter_near_end_ms": ((sample_payload.get("active_tests_near_end") or {}).get("iperf3") or {}).get("udp", {}).get("jitter_ms"),
            "participant_udp_packet_loss_near_end_pct": ((sample_payload.get("active_tests_near_end") or {}).get("iperf3") or {}).get("udp", {}).get("packet_loss_pct"),
            "participant_udp_throughput_near_end_mbps": ((sample_payload.get("active_tests_near_end") or {}).get("iperf3") or {}).get("udp", {}).get("throughput_mbps"),
        })
        add(sample.experiment_id, make_row("participant_network_sample", sample.id, sample.experiment_id,
            occurred_at=sample.sampled_at, assignment_id=sample.assignment_id,
            trace_id=sample.trace_id, request_id=sample.request_id,
            payload={"source": sample.source, "received_at": iso(sample.received_at),
                     "sample": sample_payload}, source=source_record(sample, exclude={"payload"}),
            network_fields=sample_network_fields))

    wb = Workbook()
    readme = wb.active
    readme.title = "Read Me"
    readme_rows = [
        ["LLM QoE Lab â€” Participant Research Dataset", ""],
        ["Participant code", participant.participant_code],
        ["Exported at UTC", utcnow().isoformat()],
        ["Schema version", "participant-experiment-ledger-v3-network-conditions"],
        ["Workbook structure", "One consolidated data sheet per experiment, plus this Read Me, an Experiment Manifest and a Field Guide."],
        ["Row model", "Each row is one source record. record_type identifies the source table; source_record_json preserves the complete source row."],
        ["Join keys", "experiment_id, assignment_id, task_id, trace_id and request_id link records without multiplying event or request rows."],
        ["Network attribution", "Windows participant-agent samples are linked to the participant experiment session and the active assignment/trace/request when available."],
        ["Measurement boundaries", "Configured network profiles, live gateway qdisc verification, gateway qdisc counters, Windows interface counters, Wi-Fi signal/rates, ICMP RTT variation/loss and optional iPerf3 TCP/UDP results are separate measurement sources. Link speed is not internet bandwidth. ICMP RTT variation is not UDP jitter."],
        ["Global probes", "Global Docker-network iPerf3 probes are not included in participant sheets because they cannot be attributed to this participant's access connection."],
        ["Privacy", "The Windows agent does not collect SSID, BSSID, MAC address, browsing history or packet contents."],
        ["Missing values", "Blank values mean the source did not provide a measurement. Blank is not converted to zero."],
    ]
    for row in readme_rows:
        readme.append(row)
    readme.freeze_panes = "A2"
    readme.column_dimensions["A"].width = 28
    readme.column_dimensions["B"].width = 120
    readme.sheet_view.showGridLines = False
    for cell in readme[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="20364B")

    manifest = wb.create_sheet("Experiment Manifest")
    manifest.append(["experiment_id", "experiment_name", "participant_session_status",
                     "participant_session_started_at", "participant_session_expires_at",
                     "participant_session_count", "participant_session_history_json",
                     "data_sheet", "record_count", "record_counts_json"])
    for exp_no, exp in enumerate(experiments, 1):
        sheet_name = f"E{exp_no:02d}_Data"
        ws = wb.create_sheet(sheet_name)
        ws.append(headers)
        exp_rows = rows_by_experiment.get(exp.id, [])
        exp_rows.sort(key=lambda row: (row[12] is None, str(row[12] or ""), row[0], row[1]))
        for row in exp_rows:
            ws.append(row)
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
        ws.sheet_view.showGridLines = False
        ws.row_dimensions[1].height = 34
        for cell in ws[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="20364B")
            cell.alignment = Alignment(wrap_text=True, vertical="center")
        for col_idx, column in enumerate(ws.columns, 1):
            sample_cells = list(column[:201])
            width = min(48, max(13, max((len(str(c.value or "")) for c in sample_cells), default=10) + 2))
            ws.column_dimensions[get_column_letter(col_idx)].width = width
        session_rows = participant_sessions_by_experiment.get(exp.id, [])
        session = session_rows[-1] if session_rows else None
        session_history = [{
            "session_id": item.id,
            "attempt_no": item.attempt_no,
            "status": item.status,
            "started_at": iso(item.started_at),
            "expires_at": iso(item.expires_at),
            "active_assignment_id": item.active_assignment_id,
            "active_trace_id": item.active_trace_id,
        } for item in session_rows]
        manifest.append([
            exp.id, exp.name, getattr(session, "status", None),
            iso(getattr(session, "started_at", None)), iso(getattr(session, "expires_at", None)),
            len(session_rows), json_value(session_history),
            sheet_name, len(exp_rows), json_value(counts_by_experiment.get(exp.id, {})),
        ])

    manifest.freeze_panes = "A2"
    manifest.auto_filter.ref = manifest.dimensions
    manifest.sheet_view.showGridLines = False
    for cell in manifest[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="20364B")
    for col_idx, column in enumerate(manifest.columns, 1):
        sample_cells = list(column[:201])
        width = min(48, max(14, max((len(str(c.value or "")) for c in sample_cells), default=10) + 2))
        manifest.column_dimensions[get_column_letter(col_idx)].width = width

    # PARTICIPANT_WORKBOOK_FIELD_GUIDE_V1
    _participant_labels = {
        "record_type":"Record Type","record_id":"Record ID","experiment_id":"Experiment ID",
        "experiment_name":"Experiment Name","participant_user_id":"Participant User ID",
        "participant_code":"Participant Code","assignment_id":"Assignment ID","task_id":"Task ID",
        "task_code":"Task Code","task_title":"Task Title","trace_id":"Trace ID","request_id":"Request ID",
        "occurred_at_utc":"Record Time (UTC)","status":"Record Status","provider_model":"AI Provider / Model",
        "prompt_text":"Prompt Text","response_text":"AI Response Text","ttft_ms":"Time to First Token (ms)",
        "itl_mean_ms":"Mean Inter-Token Latency (ms)","tpot_ms":"Time per Output Token (ms)",
        "queue_time_ms":"Queue Time (ms)","server_e2e_latency_ms":"Server End-to-End Latency (ms)",
        "input_tokens":"Input Tokens","output_tokens":"Output Tokens","chunk_count":"Response Chunk Count",
        "response_bytes":"Response Size (Bytes)","response_chars":"Response Length (Characters)",
        "qoe_score_1_to_5":"QoE Score (1â€“5)","instrument":"Questionnaire Instrument",
        "answers_json":"Questionnaire Answers (JSON)","payload_json":"Complete Payload (JSON)",
        "source_record_json":"Complete Source Record (JSON)","configured_latency_ms":"Configured Network Delay (ms)",
        "configured_jitter_ms":"Configured Jitter (ms)","configured_packet_loss_pct":"Configured Packet Loss (%)",
        "configured_bandwidth_mbps":"Configured Bandwidth Limit (Mbps)",
        "gateway_profile_applied":"Gateway Reported Applied","gateway_profile_verified":"Gateway Verification Passed",
        "applied_latency_ms":"Gateway-Reported Applied Delay (ms)","applied_jitter_ms":"Gateway-Reported Applied Jitter (ms)",
        "applied_packet_loss_pct":"Gateway-Reported Applied Packet Loss (%)",
        "applied_bandwidth_mbps":"Gateway-Reported Applied Bandwidth (Mbps)",
        "gateway_profile_verification_json":"Gateway Verification Details (JSON)",
        "gateway_qdisc_measurement_json":"Gateway qdisc Measurement (JSON)"
    }
    _participant_labels.update({
        "configured_word_delay_ms":"Configured Word Presentation Delay (ms)",
        "configured_profile_name":"Configured Profile Name",
        "configured_dynamic_profile":"Dynamic Profile Enabled",
        "configured_dynamic_stage":"Configured Dynamic Stage",
        "configured_profile_json":"Configured Network Profile (JSON)",
        "gateway_profile_event_type":"Gateway Profile Event Type",
        "gateway_profile_event_at_utc":"Gateway Profile Event Time (UTC)",
        "gateway_ack_json":"Gateway Acknowledgement (JSON)",
        "applied_profile_json":"Gateway-Reported Applied Profile (JSON)",
        "previous_configured_profile_json":"Previous Configured Profile (JSON)",
        "network_mode":"Network Application Mode",
        "applied_immediately":"Applied Immediately",
        "will_apply_on_next_response":"Will Apply on Next Response",
        "dynamic_stage":"Dynamic Profile Stage",
        "elapsed_seconds":"Elapsed Time (Seconds)",
        "automatic":"Automatically Triggered Change",
        "word_delay_semantics":"Word Delay Semantics",
        "qdisc_start_snapshot_json":"Starting qdisc Snapshot (JSON)"
    })
    _participant_network_docs = {
        "configured_profile_name": ("Name of the assigned/requested network profile.", "Read from assignment condition or the latest applicable profile event.", "Experiment assignment / Event ledger", "Text", "When a named profile exists.", "A configured profile is not proof of gateway application."),
        "configured_latency_ms": ("One-way delay value configured for emulation.", "Read from the configured profile latency_ms field.", "Experiment assignment / Event ledger", "ms", "When the profile defines latency_ms.", "Configured input; measured RTT and one-way delay are separate."),
        "configured_jitter_ms": ("Jitter value configured for emulation.", "Read from the configured profile jitter_ms field.", "Experiment assignment / Event ledger", "ms", "When the profile defines jitter_ms.", "Not the same as measured UDP jitter or RTT variation."),
        "configured_packet_loss_pct": ("Packet-loss percentage configured for emulation.", "Read from the configured profile loss_pct field.", "Experiment assignment / Event ledger", "%", "When the profile defines loss_pct.", "Configured target; measured loss is a separate observation."),
        "configured_bandwidth_mbps": ("Bandwidth cap configured for emulation.", "Read from the configured profile bandwidth_mbps field.", "Experiment assignment / Event ledger", "Mbps", "When the profile defines bandwidth_mbps.", "Configured cap; not measured throughput."),
        "configured_word_delay_ms": ("Application-level word-presentation pacing delay.", "Read from configured profile word_delay_ms.", "Experiment assignment / request configuration", "ms", "When the profile defines word_delay_ms.", "Not physical network latency."),
        "configured_dynamic_profile": ("Whether a staged dynamic profile is configured.", "Read from dynamic_profile in the configured profile.", "Experiment assignment / Event ledger", "Boolean", "When present in the configured profile.", "Does not prove all stages were applied."),
        "configured_dynamic_stage": ("Stage identifier included in the configured profile.", "Read from dynamic_stage in the configured profile.", "Experiment assignment / Event ledger", "Stage identifier", "When explicitly recorded.", "Use the event history and timestamps for transitions."),
        "configured_profile_json": ("Complete configured profile, including values not flattened into separate columns.", "Serialized from assignment or event configuration.", "Experiment assignment / Event ledger", "JSON", "When a configured profile exists.", "Configuration is not gateway verification or measured performance."),
        "gateway_profile_applied": ("Gateway-reported result of the latest application attempt.", "Read from gateway acknowledgement applied flag or explicit event field.", "Gateway acknowledgement / Event ledger", "Boolean", "When an application attempt was recorded.", "Check gateway_profile_verified separately."),
        "gateway_profile_verified": ("Whether gateway verification reported the live profile as matching.", "Read from profile_verification.verified or event field.", "Gateway verification payload", "Boolean", "When a verification result exists.", "Do not describe a profile as verified when this is false or missing."),
        "applied_latency_ms": ("Latency value from the latest gateway acknowledgement reporting application.", "Read from the last applied acknowledgement, not simply the latest requested profile event.", "Gateway acknowledgement", "ms", "When the gateway reported an applied profile.", "Gateway-reported value; verification is separate."),
        "applied_jitter_ms": ("Jitter value from the latest gateway acknowledgement reporting application.", "Read from the last applied acknowledgement profile.", "Gateway acknowledgement", "ms", "When the gateway reported an applied profile.", "Gateway-reported value; not measured jitter."),
        "applied_packet_loss_pct": ("Packet-loss value from the latest gateway acknowledgement reporting application.", "Read from the last applied acknowledgement profile.", "Gateway acknowledgement", "%", "When the gateway reported an applied profile.", "Gateway-reported value; measured packet loss is separate."),
        "applied_bandwidth_mbps": ("Bandwidth limit from the latest gateway acknowledgement reporting application.", "Read from the last applied acknowledgement profile.", "Gateway acknowledgement", "Mbps", "When the gateway reported an applied profile.", "Gateway-reported cap; measured throughput is separate."),
        "gateway_profile_event_type": ("Latest relevant network-profile event type at the sample/request time.", "Read from the trace-linked Event record.", "Application Event ledger", "Event type", "When a relevant event exists.", "Can be a change, failure, rollback or application event."),
        "gateway_profile_event_at_utc": ("UTC timestamp of the latest relevant network-profile event.", "Read from Event.occurred_at.", "Application Event ledger", "UTC timestamp", "When a relevant event exists.", "Not necessarily the exact instant every packet experienced the setting."),
        "gateway_profile_verification_json": ("Complete gateway profile-verification details.", "Serialized from the latest available verification payload.", "Gateway verification payload", "JSON", "When verification details exist.", "Inspect the verified flag and reported live qdisc state."),
        "gateway_ack_json": ("Complete latest gateway acknowledgement.", "Serialized from gateway_ack or rollback_gateway_ack.", "Gateway acknowledgement", "JSON", "When a gateway acknowledgement exists.", "A gateway report; preserve verification as a separate field."),
        "applied_profile_json": ("Complete profile object from the last acknowledgement reporting application.", "Serialized from the most recent applied gateway acknowledgement.", "Gateway acknowledgement", "JSON", "When an applied profile is reported.", "Can differ from a newer configured profile if a change failed or is deferred."),
        "previous_configured_profile_json": ("Profile selected before the recorded change/failure.", "Read from previous_configured_profile or failed_configured_profile.", "Application Event ledger", "JSON", "When recorded by a profile-change event.", "Useful for reconstructing transitions; does not prove prior application."),
        "network_mode": ("Application mode recorded for the profile change.", "Read from network-profile event payload.", "Application Event ledger", "Text", "When network_mode is recorded.", "Check application and verification flags."),
        "applied_immediately": ("Whether a dynamic profile change was reported as applied immediately.", "Read from profile-change event.", "Application Event ledger", "Boolean", "When recorded.", "False may indicate deferred application."),
        "will_apply_on_next_response": ("Whether the new profile is scheduled for the next response.", "Read from profile-change event or acknowledgement.", "Application Event ledger", "Boolean", "When recorded.", "A scheduled change is not already applied."),
        "dynamic_stage": ("Stage identifier associated with a dynamic profile event.", "Read from event stage or configured dynamic_stage.", "Application Event ledger", "Stage identifier", "When a stage is recorded.", "Pair with elapsed_seconds and UTC event time."),
        "elapsed_seconds": ("Elapsed time when the dynamic stage event was triggered.", "Read from event payload.", "Application Event ledger", "Seconds", "When recorded on a dynamic event.", "Confirm the schedule's time origin in the experiment protocol."),
        "automatic": ("Whether the dynamic change was automatically triggered.", "Read from event payload.", "Application Event ledger", "Boolean", "When recorded.", "Distinguishes scheduled from manually initiated changes."),
        "word_delay_semantics": ("How application-level word delay is intended to take effect.", "Read from event payload.", "Application Event ledger", "Text", "When recorded.", "Word pacing is distinct from physical network delay."),
        "qdisc_start_snapshot_json": ("Starting traffic-control qdisc counters captured around profile application.", "Serialized from qdisc_start_snapshot or acknowledgement counters.", "Gateway traffic-control diagnostics", "JSON counters", "When captured by the gateway.", "Requires a later matching snapshot to calculate deltas."),
        "gateway_qdisc_measurement_json": ("Complete gateway qdisc measurement payload associated with the participant record.", "Serialized from gateway qdisc measurement telemetry.", "Gateway traffic-control diagnostics", "JSON", "When qdisc measurement data is attached to the participant record.", "Inspect interface, measurement window and counter semantics before interpreting."),
    }
    def _participant_category(_field):
        _groups = [
            ("Identity & Join Keys", {"record_type","record_id","experiment_id","experiment_name","participant_user_id","participant_code","assignment_id","task_id","task_code","task_title","trace_id","request_id"}),
            ("Record Timing & Status", {"occurred_at_utc","status"}),
            ("AI Prompt & Response", {"provider_model","prompt_text","response_text"}),
            ("AI Timing & Generation", {"ttft_ms","itl_mean_ms","tpot_ms","queue_time_ms","server_e2e_latency_ms","input_tokens","output_tokens","chunk_count","response_bytes","response_chars"}),
            ("Participant Feedback", {"qoe_score_1_to_5","instrument","answers_json"}),
            ("Configured Network Profile", {"configured_latency_ms","configured_jitter_ms","configured_packet_loss_pct","configured_bandwidth_mbps","configured_word_delay_ms","configured_profile_name","configured_dynamic_profile","configured_dynamic_stage","configured_profile_json"}),
            ("Dynamic Configuration History", {"gateway_profile_event_type","gateway_profile_event_at_utc","previous_configured_profile_json","network_mode","applied_immediately","will_apply_on_next_response","dynamic_stage","elapsed_seconds","automatic","word_delay_semantics"}),
            ("Gateway Applied & Verified Profile", {"gateway_profile_applied","gateway_profile_verified","applied_latency_ms","applied_jitter_ms","applied_packet_loss_pct","applied_bandwidth_mbps","gateway_profile_verification_json","gateway_qdisc_measurement_json","gateway_ack_json","applied_profile_json","qdisc_start_snapshot_json"}),
            ("Participant Interface & Network", {x for x in headers if x.startswith("participant_")}),
            ("Raw Provenance & Payloads", {"payload_json","source_record_json"})
        ]
        for _name,_members in _groups:
            if _field in _members:
                return _name
        return "Additional / Supporting Information"
    _data_sheets = [s for s in wb.worksheets if s.title.startswith("E") and s.title.endswith("_Data")]
    _guide_rows = []
    for _ds in (_data_sheets or [None]):
        _sheet_name = _ds.title if _ds else "E##_Data (per experiment)"
        for _field in headers:
            _label = _participant_labels.get(_field, " ".join(x.upper() if x.lower() in {"id","utc","json","ttft","itl","tpot","qoe","icmp","tcp","udp"} else x.capitalize() for x in _field.replace("_"," ").split()))
            _doc = _participant_network_docs.get(_field)
            if _doc:
                _guide_rows.append([_sheet_name,_participant_category(_field),_label,_field,*_doc])
            else:
                _guide_rows.append([_sheet_name,_participant_category(_field),_label,_field,
                    f"{_label}; retained from the original application record or telemetry payload.",
                    "Read from the source record or expanded from its structured JSON payload.",
                    "Application database, gateway acknowledgement or participant network agent, depending on record_type.",
                    "Unit is stated in the field name where applicable.",
                    "Available only when the corresponding source record and measurement exist.",
                    "Blank means not reported or not applicable; it is not zero."])
    for _ds in _data_sheets:
        _ds.insert_rows(1)
        _ds.freeze_panes = "A3"
        _start = 1
        _last = None
        for _col,_field in enumerate(headers,1):
            _cat = _participant_category(_field)
            _ds.cell(2,_col).value = _participant_labels.get(_field, " ".join(x.upper() if x.lower() in {"id","utc","json","ttft","itl","tpot","qoe","icmp","tcp","udp"} else x.capitalize() for x in _field.replace("_"," ").split()))
            if _last is None:
                _last = _cat
            elif _cat != _last:
                _ds.merge_cells(start_row=1,start_column=_start,end_row=1,end_column=_col-1)
                _ds.cell(1,_start).value = _last
                _start = _col
                _last = _cat
        if headers:
            _ds.merge_cells(start_row=1,start_column=_start,end_row=1,end_column=len(headers))
            _ds.cell(1,_start).value = _last
        _ds.auto_filter.ref = f"A2:{get_column_letter(len(headers))}{_ds.max_row}"
        _ds.row_dimensions[1].height = 30
        _ds.row_dimensions[2].height = 42
        for _cell in _ds[1]:
            if _cell.value is not None:
                _cell.font = Font(bold=True,color="FFFFFF")
                _cell.fill = PatternFill("solid",fgColor="24476A")
                _cell.alignment = Alignment(horizontal="center",vertical="center",wrap_text=True)
        for _cell in _ds[2]:
            _cell.font = Font(bold=True,color="18334D")
            _cell.fill = PatternFill("solid",fgColor="DCE6F1")
            _cell.alignment = Alignment(horizontal="center",vertical="center",wrap_text=True)
    _guide = wb.create_sheet("Field Guide")
    _guide_headers = ["Worksheet","Category","Readable Field Name","Original Field Name","What It Captures","How It Is Captured","Data Source","Unit","When It Is Available","Interpretation / Research Notes"]
    _guide.append(_guide_headers)
    for _row in _guide_rows:
        _guide.append(_row)
    _guide.freeze_panes = "A2"
    _guide.auto_filter.ref = _guide.dimensions
    _guide.sheet_view.showGridLines = False
    _guide.row_dimensions[1].height = 36
    for _cell in _guide[1]:
        _cell.font = Font(bold=True,color="FFFFFF")
        _cell.fill = PatternFill("solid",fgColor="20364B")
        _cell.alignment = Alignment(horizontal="center",vertical="center",wrap_text=True)
    for _idx,_width in enumerate([26,34,36,36,58,62,44,28,48,58],1):
        _guide.column_dimensions[get_column_letter(_idx)].width = _width

    output = BytesIO()
    wb.save(output)
    safe_code = re.sub(r"[^A-Za-z0-9_-]", "_", participant.participant_code or "participant")
    filename = f"llm-qoe-participant-{safe_code}-experiment-ledger.xlsx"
    return Response(output.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'})

