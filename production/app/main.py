import asyncio, json, time, uuid, os, hashlib, re, math
from datetime import datetime, timezone
from pathlib import Path
from contextlib import asynccontextmanager
from fastapi import FastAPI, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse, JSONResponse
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
import httpx, secrets, hmac
from redis.asyncio import Redis
from redis.exceptions import RedisError
from prometheus_client import Counter, Histogram, generate_latest, CONTENT_TYPE_LATEST
from .config import settings
from .db import Base, engine, get_db, SessionLocal
from .models import User, Experiment, Task, Assignment, Trace, ChatRequest, Questionnaire, RubricScore, Event, ModelSnapshot, StudyTaskSession, uid, utcnow
from .security import hash_password, verify_password, create_access_token, current_user, admin_user
from .schemas import LoginIn, ParticipantCreate, TaskSeedIn, RandomizeIn, ChatIn, EventIn, QuestionnaireIn, RubricScoreIn, ModelFreezeIn, PrepareIn, ConsentIn
from .telemetry import record_event
from .protocol import NASA_TLX, P852_QOE, NETWORK_PROFILES, CONSENT_SUMMARY
from .study_assets import discover_behaviour_profiles, database_task_records, asset_status, extract_task_stages, extract_final_reflection, build_stage_system_prompt, task_has_final_reflection

class ExperimentCreateRequest(BaseModel):
    name: str
    description: str = ""
    seed: int


class LiveNetworkProfileIn(BaseModel):
    trace_id: str | None = None
    name: str = "live-update"
    latency_ms: int = 0
    jitter_ms: float = 0
    loss_pct: float = 0
    bandwidth_mbps: float = 0


class StudyTaskStartIn(BaseModel):
    assignment_id: str


class StudyTaskTurnIn(BaseModel):
    assignment_id: str
    trace_id: str
    action: str
    text: str = ""


def gateway_token_value():
    """Read only the dedicated generated gateway token; never log or return it."""
    token_path = Path(settings.gateway_token_file)
    try:
        token = token_path.read_text(encoding="utf-8").strip()
        if token:
            return token
    except (OSError, UnicodeError):
        pass
    return settings.gateway_token or ""


REQUESTS = Counter("llm_qoe_requests_total","LLM QoE API requests",["route","status"])
STREAM_E2E = Histogram("llm_qoe_stream_e2e_seconds","End-to-end streaming latency")
TTFT = Histogram("llm_qoe_ttft_seconds","Time to first visible output")
QUEUE = Histogram("llm_qoe_queue_seconds","Application admission queue time")
ACTIVE = asyncio.Semaphore(int(os.getenv("API_MAX_CONCURRENT_STREAMS","32")))
# NetEm is a shared physical gateway profile. Serialize full requests so one
# participant cannot change another participant's network condition.
redis_client = Redis.from_url(settings.redis_url, decode_responses=True)

async def apply_gateway_profile(profile: dict):
    if not settings.gateway_control_url:
        if settings.require_gateway:
            raise RuntimeError("GATEWAY_NOT_CONFIGURED")
        return {"applied":False,"reason":"gateway control URL not configured"}
    token = gateway_token_value()
    if not token:
        raise RuntimeError("GATEWAY_TOKEN_NOT_CONFIGURED")
    config={k:profile.get(k,0) for k in ("latency_ms","jitter_ms","loss_pct","bandwidth_mbps")}
    async with httpx.AsyncClient(
        timeout=15,
        verify=settings.gateway_ca_bundle or True,
    ) as client:
        response=await client.post(
            settings.gateway_control_url.rstrip("/")+"/profile",
            json=config,
            headers={"Authorization":f"Bearer {token}"},
        )
        response.raise_for_status()
        return response.json()

async def get_gateway_status():
    token = gateway_token_value()
    if not settings.gateway_control_url or not token:
        return {"available":False}
    async with httpx.AsyncClient(
        timeout=15,
        verify=settings.gateway_ca_bundle or True,
    ) as client:
        response=await client.get(
            settings.gateway_control_url.rstrip("/")+"/status",
            headers={"Authorization":f"Bearer {token}"},
        )
        response.raise_for_status()
        return response.json()


async def gateway_is_ready():
    if not (settings.gateway_control_url and gateway_token_value()):
        return False
    try:
        status = await get_gateway_status()
        return isinstance(status, dict)
    except Exception:
        return False


def calculate_qdisc_deltas(start_snapshot: dict | None, end_snapshot: dict | None):
    """Return per-qdisc tc counter deltas; preserve WAN and IFB directions separately."""
    if not start_snapshot or not end_snapshot:
        return {"available": False, "reason": "missing_start_or_end_qdisc_snapshot"}
    fields = ("bytes", "packets", "dropped", "overlimits", "requeues")
    result = {"available": True, "counter_source": "tc -s qdisc show",
              "wan_interface": end_snapshot.get("wan_interface"),
              "ifb_interface": end_snapshot.get("ifb_interface"),
              "wan_qdisc_deltas": [], "ifb_qdisc_deltas": [],
              "measurement_note": (
                  "Counters are per qdisc and are not summed across parent/child qdiscs. "
                  "The window begins after profile application and ends before baseline reset. "
                  "It includes a small amount of gateway-control traffic and is not a pure application-packet count."
              )}
    for source_key, target_key in (("wan_qdiscs", "wan_qdisc_deltas"), ("ifb_qdiscs", "ifb_qdisc_deltas")):
        before = {(x.get("device"), x.get("kind"), x.get("handle"), x.get("placement")): x
                  for x in start_snapshot.get(source_key, [])}
        after = {(x.get("device"), x.get("kind"), x.get("handle"), x.get("placement")): x
                 for x in end_snapshot.get(source_key, [])}
        for key in sorted(set(before) | set(after), key=lambda x: tuple(str(v) for v in x)):
            old, new = before.get(key), after.get(key)
            row = {"device": key[0], "kind": key[1], "handle": key[2], "placement": key[3],
                   "counter_reset_or_qdisc_changed": old is None or new is None}
            for field in fields:
                if old is None or new is None:
                    row[field] = None
                else:
                    delta = int(new.get(field, 0)) - int(old.get(field, 0))
                    row[field] = delta if delta >= 0 else None
                    if delta < 0:
                        row["counter_reset_or_qdisc_changed"] = True
            result[target_key].append(row)
    return result

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Schema lifecycle is owned by Alembic migrations in the container entrypoint.
    # Bootstrap is only performed when explicitly configured; never print password.
    if settings.admin_bootstrap_password:
        async with SessionLocal() as db:
            existing = await db.scalar(select(User).where(User.username == settings.admin_bootstrap_username))
            if not existing:
                db.add(User(username=settings.admin_bootstrap_username,
                            password_hash=hash_password(settings.admin_bootstrap_password),
                            role="admin", active=True))
                await db.commit()
    yield
    await redis_client.aclose()
    await engine.dispose()

app = FastAPI(title=settings.app_name, version="2.0.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=settings.allowed_origins,
                   allow_credentials=True, allow_methods=["GET","POST","PATCH","OPTIONS"],
                   allow_headers=["Authorization","Content-Type","X-Trace-ID","X-Client-Event-ID","X-CSRF-Token"])


@app.middleware("http")
async def request_context(request: Request, call_next):
    trace = request.headers.get("X-Trace-ID") or f"trc_{uuid.uuid4().hex}"
    request.state.trace_id = trace
    started=time.perf_counter()
    try:
        response=await call_next(request)
        response.headers["X-Trace-ID"]=trace
        response.headers["X-Content-Type-Options"]="nosniff"
        response.headers["Referrer-Policy"]="same-origin"
        response.headers["Cache-Control"]="no-store" if request.url.path.startswith("/api") else "no-cache"
        route=request.scope.get("route")
        route_name=getattr(route,"path",request.url.path)
        REQUESTS.labels(route_name,str(response.status_code)).inc()
        return response
    except Exception:
        route=request.scope.get("route")
        route_name=getattr(route,"path",request.url.path)
        REQUESTS.labels(route_name,"500").inc()
        raise

@app.middleware("http")
async def rate_limit_guard(request: Request, call_next):
    if request.method=="POST" and request.url.path in {"/api/auth/login","/api/chat/stream"}:
        ip=request.client.host if request.client else "unknown"
        limit=10 if request.url.path=="/api/auth/login" else settings.rate_limit_per_minute
        key=f"rate:{request.url.path}:{ip}"
        try:
            count=await redis_client.incr(key)
            if count==1: await redis_client.expire(key,60)
            if count>limit: return JSONResponse({"detail":"Rate limit exceeded; retry later"},status_code=429)
        except RedisError:
            if settings.app_env=="production":
                return JSONResponse({"detail":"Rate limiter unavailable"},status_code=503)
    return await call_next(request)

@app.middleware("http")
async def csrf_guard(request: Request, call_next):
    if request.method in {"POST","PUT","PATCH","DELETE"} and request.url.path not in {"/api/auth/login"}:
        cookie=request.cookies.get("qoe_csrf")
        header=request.headers.get("X-CSRF-Token")
        if request.cookies.get("qoe_access") and (not cookie or not header or not hmac.compare_digest(cookie,header)):
            return JSONResponse({"detail":"CSRF token missing or invalid"},status_code=403)
    return await call_next(request)

@app.post("/api/auth/logout")
async def logout(response: Response):
    response.delete_cookie("qoe_access",path="/")
    response.delete_cookie("qoe_csrf",path="/")
    return {"logged_out":True}

@app.get("/health/live")
async def live():
    return {"status":"alive","service":"llm-qoe-api"}

@app.get("/health/network-probe")
async def network_probe(bytes: int = 131072):
    if bytes < 1024 or bytes > 1048576:
        raise HTTPException(422, "Probe size must be between 1 KiB and 1 MiB")
    from fastapi.responses import Response as RawResponse
    return RawResponse(content=b"Q" * bytes, media_type="application/octet-stream",
                       headers={"Cache-Control": "no-store, no-cache, must-revalidate",
                                "X-Probe-Bytes": str(bytes)})


@app.get("/health/ready")
async def ready(db: AsyncSession=Depends(get_db)):
    try:
        await db.execute(select(1))
        await redis_client.ping()
        return {"status":"ready","database":"ok","redis":"ok"}
    except Exception:
        raise HTTPException(503,"Database unavailable")

@app.get("/metrics")
async def metrics():
    from fastapi.responses import Response
    return Response(generate_latest(),media_type=CONTENT_TYPE_LATEST)

@app.post("/api/auth/login")
async def login(body: LoginIn, response: Response, db: AsyncSession=Depends(get_db)):
    user=await db.scalar(select(User).where(User.username==body.username))
    if not user or not user.active or not verify_password(body.password,user.password_hash):
        raise HTTPException(401,"Invalid username or password")
    token=create_access_token(user)
    csrf=secrets.token_urlsafe(32)
    response.set_cookie("qoe_access",token,httponly=True,secure=settings.cookie_secure,
                        samesite="strict",max_age=settings.access_token_minutes*60,path="/")
    response.set_cookie("qoe_csrf",csrf,httponly=False,secure=settings.cookie_secure,
                        samesite="strict",max_age=settings.access_token_minutes*60,path="/")
    return {"authenticated":True,"expires_in":settings.access_token_minutes*60,
            "user":{"id":user.id,"username":user.username,"role":user.role,"participant_code":user.participant_code}}

@app.get("/api/auth/me")
async def me(user: User=Depends(current_user)):
    return {"id":user.id,"username":user.username,"role":user.role,"participant_code":user.participant_code,
            "consent_at":user.consent_at.isoformat() if user.consent_at else None,
            "consent_version":user.consent_version}

@app.post("/api/admin/participants", status_code=201)
async def create_participant(body: ParticipantCreate, db: AsyncSession=Depends(get_db), admin: User=Depends(admin_user)):
    if await db.scalar(select(User).where(User.username==body.username)):
        raise HTTPException(409,"Username already exists")
    user=User(username=body.username,password_hash=hash_password(body.password),
              role="participant",participant_code=f"P-{uuid.uuid4().hex[:10].upper()}")
    db.add(user); await db.commit(); await db.refresh(user)
    return {"id":user.id,"username":user.username,"participant_code":user.participant_code}

@app.get("/api/admin/participants")
async def participants(db: AsyncSession=Depends(get_db), admin: User=Depends(admin_user)):
    rows=(await db.scalars(select(User).where(User.role=="participant").order_by(User.created_at.desc()))).all()
    return [{"id":u.id,"username":u.username,"participant_code":u.participant_code,"active":u.active,
        "consent_version":u.consent_version,"consent_at":u.consent_at.isoformat() if u.consent_at else None} for u in rows]

@app.post("/api/admin/experiments",status_code=201)
async def create_experiment(body: ExperimentCreateRequest, db: AsyncSession=Depends(get_db), admin: User=Depends(admin_user)):
    exp=Experiment(name=body.name,description=body.description,seed=body.seed,
        protocol_version=settings.consent_version,created_by=admin.id)
    db.add(exp); await db.commit(); await db.refresh(exp)
    return {"id":exp.id,"name":exp.name,"status":exp.status,"seed":exp.seed}

@app.get("/api/admin/experiments")
async def experiments(db: AsyncSession=Depends(get_db), admin: User=Depends(admin_user)):
    rows=(await db.scalars(select(Experiment).order_by(Experiment.created_at.desc()))).all()
    return [{"id":e.id,"name":e.name,"status":e.status,"protocol_version":e.protocol_version} for e in rows]

@app.post("/api/admin/experiments/{experiment_id}/seed-tasks")
async def seed_tasks(experiment_id: str, db: AsyncSession=Depends(get_db), admin: User=Depends(admin_user)):
    exp=await db.get(Experiment,experiment_id)
    if not exp: raise HTTPException(404,"Experiment not found")
    existing=await db.scalar(select(func.count(Task.id)).where(Task.experiment_id==experiment_id))
    if existing: raise HTTPException(409,"Tasks already exist; refusing to overwrite protocol")
    try:
        records = database_task_records()
    except ValueError as exc:
        raise HTTPException(409, f"Study assets are not ready: {exc}")
    created=[]
    for item in records:
        row=Task(experiment_id=experiment_id,**item)
        db.add(row); created.append(row)
    await db.commit()
    return {"created":len(created),"task_codes":[x["task_code"] for x in records]}

@app.post("/api/admin/experiments/{experiment_id}/start")
async def start_experiment(experiment_id: str, db: AsyncSession=Depends(get_db), admin: User=Depends(admin_user)):
    """One-step start: seed discovered task files, activate the experiment and assign eligible participants."""
    exp = await db.get(Experiment, experiment_id)
    if not exp:
        raise HTTPException(404, "Experiment not found")
    try:
        records = database_task_records()
    except ValueError as exc:
        raise HTTPException(409, f"Study assets are not ready: {exc}")

    existing_rows = (await db.scalars(
        select(Task).where(Task.experiment_id == experiment_id)
    )).all()
    assignment_count = await db.scalar(
        select(func.count(Assignment.id)).where(Assignment.experiment_id == experiment_id)
    )
    expected = {item["task_code"]: item for item in records}
    existing_by_code = {row.task_code: row for row in existing_rows}

    if assignment_count:
        # Never rewrite task prompts or rubrics after participants have assignments.
        actual_hashes = {row.task_code: row.asset_sha256 for row in existing_rows}
        expected_hashes = {code: item["asset_sha256"] for code, item in expected.items()}
        if actual_hashes != expected_hashes:
            raise HTTPException(
                409,
                "This experiment already has participant assignments tied to a different task set. "
                "Create a new experiment to use the current 12 task assets; existing study records were preserved."
            )
    else:
        # Safe to refresh an unassigned draft experiment in place, preserving IDs where task codes match.
        for code, item in expected.items():
            row = existing_by_code.get(code)
            if row is None:
                db.add(Task(experiment_id=experiment_id, **item))
                continue
            for field, value in item.items():
                setattr(row, field, value)
        for code, row in existing_by_code.items():
            if code not in expected:
                await db.delete(row)
        await db.flush()
    eligible = (await db.scalars(select(User).where(
        User.role == "participant", User.active == True,
        User.consent_at.is_not(None), User.consent_version == exp.protocol_version
    ).order_by(User.created_at, User.id))).all()
    # Freeze the single server-owned Gemini LLM before assigning study conditions.
    await freeze_models(experiment_id, ModelFreezeIn(models=[{"arm":"llm"}]), db, admin)
    configured_profiles_raw = await redis_client.get("qoe:configured_network_profiles")
    try:
        profiles = json.loads(configured_profiles_raw) if configured_profiles_raw else NETWORK_PROFILES
    except (TypeError, json.JSONDecodeError):
        profiles = NETWORK_PROFILES
    gateway_ready = await gateway_is_ready()
    if not gateway_ready:
        profiles = [NETWORK_PROFILES[0]]
    body = RandomizeIn(participant_ids=[u.id for u in eligible], model_arms=["llm"],
                       network_profiles=profiles)
    if eligible:
        result = await randomize(experiment_id, body, db, admin)
    else:
        other_active = (await db.scalars(select(Experiment).where(
            Experiment.status == "active", Experiment.id != experiment_id))).all()
        for previous_experiment in other_active:
            previous_experiment.status = "paused"
        exp.status = "active"
        await db.commit()
        result = {"created_assignments": 0, "status": "active"}
    return {"started": True, "task_count": await db.scalar(
                select(func.count(Task.id)).where(Task.experiment_id == experiment_id)),
            "eligible_participants": len(eligible), **result}


@app.get("/api/admin/experiments/{experiment_id}/tasks")
async def list_tasks(experiment_id: str, db: AsyncSession=Depends(get_db), admin: User=Depends(admin_user)):
    rows=(await db.scalars(select(Task).where(Task.experiment_id==experiment_id).order_by(Task.task_order))).all()
    return [{"id":t.id,"task_code":t.task_code,"title":t.title,"instructions":t.instructions,"rubric":t.rubric} for t in rows]

@app.post("/api/admin/experiments/{experiment_id}/clear-random-assignments")
async def clear_random_assignments(experiment_id: str, db: AsyncSession=Depends(get_db), admin: User=Depends(admin_user)):
    """Remove only assignments with no trace; retain every started/recorded study task."""
    experiment = await db.get(Experiment, experiment_id)
    if not experiment:
        raise HTTPException(404, "Experiment not found")
    assignment_lock = redis_client.lock(f"qoe:auto-assign:{experiment_id}", timeout=120, blocking_timeout=15)
    if not await assignment_lock.acquire(blocking=True):
        raise HTTPException(503, "Assignment generation is busy; retry the clear operation shortly.")
    try:
        assignments = (await db.scalars(
            select(Assignment).where(Assignment.experiment_id == experiment_id)
        )).all()
        traced_assignment_ids = set((await db.scalars(
            select(Trace.assignment_id).where(Trace.experiment_id == experiment_id)
        )).all())
        removed = 0
        preserved = 0
        for assignment in assignments:
            has_started = bool(assignment.started_at) or assignment.status in {"in_progress", "completed"}
            if assignment.id in traced_assignment_ids or has_started:
                preserved += 1
            else:
                await db.delete(assignment)
                removed += 1
        # Prevent the participant auto-assignment hook from immediately recreating
        # the assignments that the administrator just cleared.
        if experiment.status == "active":
            experiment.status = "paused"
        await db.commit()
    finally:
        try:
            await assignment_lock.release()
        except RedisError:
            pass
    return {
        "experiment_id": experiment_id,
        "removed_unstarted_assignments": removed,
        "preserved_assignments_with_trace_data": preserved,
        "experiment_status": experiment.status,
        "task_templates_preserved": True,
        "message": "Unstarted random assignments were cleared. Started assignments and all associated research records were preserved. Resume the experiment to assign tasks again.",
    }


@app.post("/api/admin/experiments/{experiment_id}/model-freeze")
async def freeze_models(experiment_id: str, body: ModelFreezeIn, db: AsyncSession=Depends(get_db), admin: User=Depends(admin_user)):
    """Freeze server-owned model identity; never trust provider/model settings from the browser."""
    exp = await db.get(Experiment, experiment_id)
    if not exp:
        raise HTTPException(404, "Experiment not found")
    if len(body.models) != 1 or body.models[0].get("arm") != "llm":
        raise HTTPException(422, "This deployment freezes exactly one LLM model arm")

    saved = []
    for item in body.models:
        arm = "llm"
        provider = settings.llm_provider
        model_id = settings.llm_model
        repository = settings.llm_model_repository
        revision = settings.llm_model_revision
        base_url = settings.llm_base_url
        api_key = settings.llm_api_key
        max_model_len = settings.llm_max_model_len
        max_num_seqs = settings.llm_max_num_seqs

        if not settings.llm_api_key:
            raise HTTPException(409, "Gemini primary API key is not configured. Add GEMINI_API_KEY to .env.production; its value will not be displayed.")
        if not settings.llm_fallback_api_key:
            raise HTTPException(409, "Groq fallback API key is not configured. Add GROQ_API_KEY to .env.production; its value will not be displayed.")
        if not model_id or not base_url:
            raise HTTPException(409, "Gemini provider, model ID and base URL must be configured server-side")

        config = {
            "temperature": settings.temperature,
            "top_p": settings.top_p,
            "seed": settings.inference_seed,
            "max_output_tokens": settings.max_output_tokens,
            "max_model_len": max_model_len,
            "max_num_seqs": max_num_seqs,
            "provider": provider,
            "provenance_status": "verified_runtime" if provider == "vllm" else "configured_provider_identity",
            "weights_immutable": bool(provider == "vllm" and repository and revision),
        }
        engine_version = "provider-managed"
        stored_repository = repository or f"{provider}-managed"
        stored_revision = revision or "provider-managed"

        if provider == "vllm":
            if not repository or not revision or len(revision) != 40 or any(c not in "0123456789abcdef" for c in revision.lower()):
                raise HTTPException(409, f"{arm.upper()} vLLM requires configured repository and immutable 40-character commit SHA")
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", settings.vllm_image_digest):
                raise HTTPException(409, "Set the verified vLLM image digest in VLLM_IMAGE_DIGEST before freezing")
            config.update({
                "vllm_image_digest": settings.vllm_image_digest,
                "prefix_caching": False,
                "extensible_kv_cache": False,
                "block_size": 16,
                "dtype": "auto",
                "gpu_memory_utilization": 0.90,
            })
            engine_version = f"vLLM {settings.vllm_version}"
            config["provenance_status"] = "verified_runtime"
            config["weights_immutable"] = True
            try:
                async with httpx.AsyncClient(timeout=10, verify=settings.inference_ca_bundle or True) as client:
                    auth_headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
                    model_response = await client.get(base_url.rstrip("/") + "/models", headers=auth_headers)
                    model_response.raise_for_status()
                    served = [x.get("id") for x in model_response.json().get("data", [])]
                    version_response = await client.get(base_url.rsplit("/v1", 1)[0] + "/version", headers=auth_headers)
                    version_response.raise_for_status()
                    actual_version = str(version_response.json().get("version", ""))
                if model_id not in served:
                    raise HTTPException(409, f"Configured {arm.upper()} model alias is not served by inference endpoint")
                if settings.vllm_version not in actual_version:
                    raise HTTPException(409, f"Running inference engine version {actual_version} does not match pinned {settings.vllm_version}")
            except HTTPException:
                raise
            except Exception as exc:
                raise HTTPException(503, f"{arm.upper()} inference endpoint is not healthy: {type(exc).__name__}")
        elif provider == "llama_cpp":
            # Model checksum/runtime version must be recorded separately when available.
            config["provenance_status"] = "configured_runtime_unverified"
            config["weights_immutable"] = False
        elif provider in {"groq", "gemini", "openai_compatible"}:
            # API providers control model weights and revisions; do not invent a commit SHA.
            stored_repository = f"{provider}-managed"
            stored_revision = "provider-managed"
            config["provenance_status"] = "provider_managed_weights"
            config["weights_immutable"] = False
        else:
            raise HTTPException(422, f"Unsupported provider for {arm.upper()}: {provider}")

        config["model_id"] = model_id
        identity = {"provider": provider, "model_id": model_id, "repository": stored_repository,
                    "revision": stored_revision, "engine_version": engine_version, "config": config}
        canonical = json.dumps(identity, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode()).hexdigest()
        existing = await db.scalar(select(ModelSnapshot).where(
            ModelSnapshot.experiment_id == experiment_id, ModelSnapshot.arm == arm))
        if existing:
            if (existing.provider != provider or existing.model_id != model_id or
                existing.revision != stored_revision or existing.config_sha256 != digest):
                assigned_count = await db.scalar(select(func.count(Assignment.id)).where(
                    Assignment.experiment_id == experiment_id))
                if assigned_count:
                    raise HTTPException(409, "This experiment has existing assignments and a frozen model identity. Create a new experiment to use Gemini without changing its historical protocol.")
                existing.provider = provider
                existing.model_id = model_id
                existing.repository = stored_repository
                existing.revision = stored_revision
                existing.engine_version = engine_version
                existing.config = config
                existing.config_sha256 = digest
                existing.frozen_by = admin.id
            saved.append(existing)
        else:
            row = ModelSnapshot(
                experiment_id=experiment_id, arm=arm, provider=provider, model_id=model_id,
                repository=stored_repository, revision=stored_revision, engine_version=engine_version,
                config=config, config_sha256=digest, frozen_by=admin.id)
            db.add(row)
            saved.append(row)
    await db.commit()
    return {"frozen": [{
        "arm": row.arm, "provider": row.provider, "model_id": row.model_id,
        "repository": row.repository, "revision": row.revision,
        "engine_version": row.engine_version, "config_sha256": row.config_sha256,
        "provenance_status": row.config.get("provenance_status")
    } for row in saved]}

@app.post("/api/admin/experiments/{experiment_id}/randomize")
async def randomize(experiment_id: str, body: RandomizeIn, db: AsyncSession=Depends(get_db), admin: User=Depends(admin_user)):
    import random
    exp = await db.get(Experiment, experiment_id)
    if not exp:
        raise HTTPException(404, "Experiment not found")
    tasks = (await db.scalars(select(Task).where(
        Task.experiment_id == experiment_id, Task.active == True).order_by(Task.task_order))).all()
    if not tasks:
        raise HTTPException(409, "No active tasks are loaded. Add task files to study_assets/tasks and seed this experiment.")
    arms = list(dict.fromkeys(body.model_arms or ["llm"]))
    if arms != ["llm"]:
        raise HTTPException(422, "This deployment supports the LLM arm only")
    if not body.network_profiles:
        raise HTTPException(422, "At least one network profile is required")
    gateway_ready = await gateway_is_ready()
    for profile in body.network_profiles:
        bounds = {"latency_ms": (0, 2000), "jitter_ms": (0, 500), "loss_pct": (0, 30),
                  "bandwidth_mbps": (0, 1000), "word_delay_ms": (0, 10000)}
        if not profile.get("name"):
            raise HTTPException(422, "Every network profile requires a name")
        for key, (lo, hi) in bounds.items():
            try:
                value = float(profile.get(key, 0))
            except (TypeError, ValueError):
                raise HTTPException(422, f"Invalid {key} in network profile")
            if not math.isfinite(value) or not lo <= value <= hi:
                raise HTTPException(422, f"{key} must be between {lo} and {hi}")
        if not gateway_ready and any(float(profile.get(k, 0) or 0) != 0
            for k in ("latency_ms", "jitter_ms", "loss_pct", "bandwidth_mbps")):
            raise HTTPException(409, "Gateway is disabled or unreachable. Only baseline network profiles can be assigned.")
    behaviour_profiles = discover_behaviour_profiles()
    if not behaviour_profiles:
        behaviour_profiles = [{"id": "neutral", "name": "Neutral", "system_prompt": "",
                               "asset_sha256": "builtin-neutral"}]
    rng = random.Random(exp.seed)
    made = 0
    participant_ids = list(dict.fromkeys(body.participant_ids))
    assignment_lock = redis_client.lock(f"qoe:auto-assign:{experiment_id}", timeout=300, blocking_timeout=20)
    if not await assignment_lock.acquire(blocking=True):
        raise HTTPException(503, "Assignment generation is busy; retry shortly.")
    try:
      for participant_index, pid in enumerate(participant_ids):
          participant = await db.get(User, pid)
          if not participant or not participant.active or participant.role != "participant":
              raise HTTPException(404, "A selected participant was not found or is inactive")
          if not participant.consent_at or participant.consent_version != exp.protocol_version:
              raise HTTPException(409, f"Participant {participant.participant_code or pid} has not accepted this experiment's consent version")
          existing_count = await db.scalar(select(func.count(Assignment.id)).where(
              Assignment.experiment_id == experiment_id, Assignment.participant_id == pid))
          if existing_count:
              continue
          # Keep one behavioural condition stable across all tasks for this participant.
          behaviour = behaviour_profiles[participant_index % len(behaviour_profiles)]
          order = list(tasks)
          rng.shuffle(order)
          conditions = [{"model_arm": arm, "network_profile": profile}
                        for arm in arms for profile in body.network_profiles]
          rng.shuffle(conditions)
          for seq, task in enumerate(order, 1):
              condition = dict(conditions[(seq - 1) % len(conditions)])
              condition["behaviour_profile"] = {
                  "id": behaviour["id"], "name": behaviour["name"],
                  "system_prompt": behaviour["system_prompt"],
                  "asset_sha256": behaviour["asset_sha256"],
              }
              condition["task_prompt_sha256"] = hashlib.sha256((task.prompt or "").encode("utf-8")).hexdigest()
              condition["assignment_method"] = "admin-bulk-balanced"
              db.add(Assignment(experiment_id=experiment_id, task_id=task.id, participant_id=pid,
                                sequence_no=seq, condition_order=seq, condition=condition))
              made += 1
      other_active = (await db.scalars(select(Experiment).where(
          Experiment.status == "active", Experiment.id != experiment_id))).all()
      for previous_experiment in other_active:
          previous_experiment.status = "paused"
      exp.status = "active"
      await db.commit()
    finally:
      try:
          await assignment_lock.release()
      except RedisError:
          pass
    return {"created_assignments": made, "seed": exp.seed, "task_count": len(tasks),
            "behavioural_profiles": len(behaviour_profiles), "status": "active",
            "randomisation": "participant-level behavioural profile; task order and model/network conditions counterbalanced"}


async def _auto_assign_participant(db: AsyncSession, user: User):
    """Idempotently assign a newly-consented participant to the active experiment."""
    import random
    active = (await db.scalars(select(Experiment).where(Experiment.status == "active")
                               .order_by(Experiment.created_at.desc()))).first()
    if not active or active.protocol_version != user.consent_version:
        return
    lock = redis_client.lock(f"qoe:auto-assign:{active.id}", timeout=45, blocking_timeout=10)
    acquired = await lock.acquire(blocking=True)
    if not acquired:
        raise HTTPException(503, "Participant assignment is busy; retry shortly.")
    try:
        existing = await db.scalar(select(func.count(Assignment.id)).where(
            Assignment.experiment_id == active.id, Assignment.participant_id == user.id))
        if existing:
            return
        tasks = (await db.scalars(select(Task).where(
            Task.experiment_id == active.id, Task.active == True).order_by(Task.task_order))).all()
        if not tasks:
            return
        profiles = discover_behaviour_profiles() or [{"id":"neutral","name":"Neutral",
            "system_prompt":"","asset_sha256":"builtin-neutral"}]
        # Balance behavioural conditions by the number of already assigned participants.
        counts = {p["id"]: 0 for p in profiles}
        assignments = (await db.scalars(select(Assignment).where(Assignment.experiment_id == active.id))).all()
        assigned_people = {}
        for row in assignments:
            bp = (row.condition or {}).get("behaviour_profile", {}).get("id", "neutral")
            assigned_people.setdefault(row.participant_id, bp)
        for bp in assigned_people.values():
            if bp in counts: counts[bp] += 1
        chosen_id = min(counts, key=lambda key: (counts[key], key))
        behaviour = next(p for p in profiles if p["id"] == chosen_id)
        seed_material = f"{active.seed}:{user.id}:{active.id}".encode()
        seed = int(hashlib.sha256(seed_material).hexdigest()[:16], 16)
        rng = random.Random(seed)
        order = list(tasks); rng.shuffle(order)
        snapshot = await db.scalar(select(ModelSnapshot).where(
            ModelSnapshot.experiment_id == active.id, ModelSnapshot.arm == "llm"))
        if snapshot and (snapshot.provider != settings.llm_provider or snapshot.model_id != settings.llm_model):
            return
        arms = ["llm"]
        raw_profiles = await redis_client.get("qoe:configured_network_profiles")
        try: net_profiles = json.loads(raw_profiles) if raw_profiles else NETWORK_PROFILES
        except (TypeError, json.JSONDecodeError): net_profiles = NETWORK_PROFILES
        if not await gateway_is_ready(): net_profiles = [NETWORK_PROFILES[0]]
        conditions = [{"model_arm": arm, "network_profile": profile}
                      for arm in arms for profile in net_profiles]
        rng.shuffle(conditions)
        for seq, task in enumerate(order, 1):
            condition = dict(conditions[(seq - 1) % len(conditions)])
            condition["behaviour_profile"] = {"id":behaviour["id"], "name":behaviour["name"],
                "system_prompt":behaviour["system_prompt"], "asset_sha256":behaviour["asset_sha256"]}
            condition["task_prompt_sha256"] = hashlib.sha256((task.prompt or "").encode()).hexdigest()
            condition["assignment_method"] = "participant-auto-balanced"
            condition["assignment_seed"] = seed
            db.add(Assignment(experiment_id=active.id, task_id=task.id, participant_id=user.id,
                sequence_no=seq, condition_order=seq, condition=condition))
        await db.commit()
    finally:
        try: await lock.release()
        except RedisError: pass


@app.get("/api/participant/assignments")
async def my_assignments(db: AsyncSession=Depends(get_db), user: User=Depends(current_user)):
    if user.role!="participant" or not user.consent_at or user.consent_version!=settings.consent_version:
        raise HTTPException(403,"Current study consent is required")
    await _auto_assign_participant(db, user)
    active_experiment = (await db.scalars(select(Experiment).where(Experiment.status == "active")
        .order_by(Experiment.created_at.desc()))).first()
    if active_experiment and active_experiment.protocol_version == user.consent_version:
        selected_experiment = active_experiment
    else:
        # A paused experiment may still have tasks already in progress. Keep those
        # visible to the participant while preventing any new auto-assignment.
        selected_experiment = (await db.scalars(
            select(Experiment).join(Assignment, Assignment.experiment_id == Experiment.id)
            .where(Assignment.participant_id == user.id, Assignment.started_at.is_not(None))
            .order_by(Experiment.created_at.desc())
        )).first()
    if not selected_experiment:
        return []
    rows=(await db.execute(select(Assignment,Task).join(Task,Task.id==Assignment.task_id)
                           .where(Assignment.participant_id==user.id,
                                  Assignment.experiment_id==selected_experiment.id)
                           .order_by(Assignment.sequence_no, Task.task_order, Task.task_code))).all()
    result = []
    for a, t in rows:
        stages = extract_task_stages(t.prompt or "")
        result.append({
            "assignment_id": a.id, "sequence": a.sequence_no, "status": a.status, "task_id": t.id,
            "task_code": t.task_code, "title": t.title,
            "prompt": "" if stages else t.prompt, "instructions": t.instructions,
            "task_mode": "staged" if stages else "chat", "stage_count": len(stages),
            "model_arm": "llm",
            "network_profile": (a.condition or {}).get("network_profile", {}),
        })
    return result

@app.post("/api/participant/study-task/start")
async def start_study_task(body: StudyTaskStartIn, db: AsyncSession=Depends(get_db), user: User=Depends(current_user)):
    if user.role != "participant" or not user.consent_at or user.consent_version != settings.consent_version:
        raise HTTPException(403, "Current study consent is required")
    assignment = await db.get(Assignment, body.assignment_id)
    if not assignment or assignment.participant_id != user.id:
        raise HTTPException(404, "Assignment not found")
    task = await db.get(Task, assignment.task_id)
    if not task:
        raise HTTPException(404, "Task not found")
    stages = extract_task_stages(task.prompt or "")
    if not stages:
        raise HTTPException(409, "This task does not use the staged task controller")
    existing = await db.scalar(select(StudyTaskSession).where(StudyTaskSession.assignment_id == assignment.id))
    if existing:
        return {"started": True, "session_id": existing.id, "trace_id": existing.trace_id,
                "active_stage": existing.active_stage, "stage_count": len(stages),
                "status": existing.status, "final_reflection_requested": existing.final_reflection_requested,
                "transcript": existing.transcript or [],
                "final_reflection_prompt": extract_final_reflection(task.prompt) if existing.final_reflection_requested else None}
    prompt_hash = hashlib.sha256((task.prompt or "").encode("utf-8")).hexdigest()
    source_hash = task.asset_sha256 or prompt_hash
    version = (source_hash[:16] if source_hash else "unversioned")
    arm = "llm"
    trace = Trace(experiment_id=assignment.experiment_id, task_id=task.id, assignment_id=assignment.id,
                  participant_id=user.id, model_arm=arm,
                  client_metadata={"task_version": version, "task_source_sha256": source_hash,
                                   "task_mode": "staged"})
    db.add(trace)
    await db.flush()
    session = StudyTaskSession(experiment_id=assignment.experiment_id, assignment_id=assignment.id,
        trace_id=trace.id, participant_id=user.id, task_version=version,
        task_source_sha256=source_hash, active_stage=0, status="active", transcript=[])
    db.add(session)
    assignment.status = "in_progress"
    if not assignment.started_at:
        assignment.started_at = utcnow()
    await record_event(db, trace.id, "study_task_started", {
        "task_code": task.task_code, "task_version": version, "task_source_sha256": source_hash,
        "stage_count": len(stages), "behaviour_profile": {
            k:v for k,v in ((assignment.condition or {}).get("behaviour_profile") or {}).items()
            if k != "system_prompt"
        }
    }, participant_id=user.id)
    await db.commit()
    return {"started": True, "session_id": session.id, "trace_id": trace.id,
            "active_stage": 0, "stage_count": len(stages), "status": "active", "transcript": []}


@app.get("/api/participant/study-task/session")
async def study_task_session(assignment_id: str, db: AsyncSession=Depends(get_db),
                             user: User=Depends(current_user)):
    if user.role != "participant" or not user.consent_at or user.consent_version != settings.consent_version:
        raise HTTPException(403, "Current study consent is required")
    assignment = await db.get(Assignment, assignment_id)
    if not assignment or assignment.participant_id != user.id:
        raise HTTPException(404, "Assignment not found")
    session = await db.scalar(select(StudyTaskSession).where(StudyTaskSession.assignment_id == assignment.id))
    if not session:
        return {"started": False}
    task = await db.get(Task, assignment.task_id)
    stages = extract_task_stages(task.prompt or "") if task else []
    return {"started": True, "trace_id": session.trace_id, "status": session.status,
            "active_stage": session.active_stage, "stage_count": len(stages),
            "final_reflection_requested": session.final_reflection_requested,
            "transcript": session.transcript or [],
            "final_reflection_prompt": extract_final_reflection(task.prompt) if session.final_reflection_requested and task else None}


@app.post("/api/participant/study-task/turn")
async def study_task_turn(body: StudyTaskTurnIn, db: AsyncSession=Depends(get_db),
                          user: User=Depends(current_user)):
    if user.role != "participant" or not user.active or not user.consent_at or user.consent_version != settings.consent_version:
        raise HTTPException(403, "Active participant with current study consent required")
    assignment = await db.get(Assignment, body.assignment_id)
    session = await db.scalar(select(StudyTaskSession).where(
        StudyTaskSession.assignment_id == body.assignment_id))
    if not assignment or assignment.participant_id != user.id or not session or session.trace_id != body.trace_id:
        raise HTTPException(404, "Staged task session not found")
    if session.status != "active":
        raise HTTPException(409, "Staged task session is not active")
    task = await db.get(Task, assignment.task_id)
    stages = extract_task_stages(task.prompt or "") if task else []
    if not stages:
        raise HTTPException(409, "Task stage definitions are unavailable")
    action = body.action
    answered_stage = session.active_stage
    text_value = body.text.strip()
    if len(text_value) > settings.max_prompt_chars:
        raise HTTPException(413, "Response is too long")
    if action not in {"begin", "continue", "clarify", "final_reflection"}:
        raise HTTPException(422, "Unsupported staged-task action")
    if action == "begin":
        if session.transcript:
            raise HTTPException(409, "The staged task has already begun")
        prompt_value = ""
    elif action == "final_reflection":
        if not session.final_reflection_requested:
            raise HTTPException(409, "Final reflection is not open")
        if not text_value:
            raise HTTPException(422, "Final reflection cannot be empty")
        session.transcript = [*(session.transcript or []), {
            "role": "user", "content": text_value, "stage": "final_reflection", "action": "final_reflection"
        }]
        session.status = "completed"
        session.completed_at = utcnow()
        assignment.status = "completed"
        assignment.completed_at = utcnow()
        await record_event(db, session.trace_id, "study_task_completed", {
            "task_version": session.task_version, "stage_count": len(stages)
        }, participant_id=user.id)
        await db.commit()
        return {"completed": True, "status": "completed"}
    else:
        if not text_value:
            raise HTTPException(422, "Enter a response before continuing")
        if action == "continue":
            if session.active_stage >= len(stages) - 1:
                session.transcript = [*(session.transcript or []), {
                    "role": "user", "content": text_value, "stage": session.active_stage,
                    "action": "submitted_answer"
                }, {
                    "role": "assistant", "content": "Thank you for explaining your reasoning.",
                    "stage": session.active_stage, "action": "brief_acknowledgement"
                }]
                if task_has_final_reflection(task.prompt):
                    session.final_reflection_requested = True
                    await record_event(db, session.trace_id, "study_task_final_reflection_opened", {
                        "stage": session.active_stage, "final_reflection_prompt": extract_final_reflection(task.prompt)
                    }, participant_id=user.id)
                    await db.commit()
                    return {"final_reflection_available": True,
                            "acknowledgement": "Thank you for explaining your reasoning.",
                            "final_reflection_prompt": extract_final_reflection(task.prompt),
                            "active_stage": session.active_stage}
                session.status = "completed"
                session.completed_at = utcnow()
                assignment.status = "completed"
                assignment.completed_at = utcnow()
                await record_event(db, session.trace_id, "study_task_completed", {
                    "task_version": session.task_version, "stage_count": len(stages),
                    "completion_reason": "final_stage_is_participant_summary"
                }, participant_id=user.id)
                await db.commit()
                return {"completed": True, "status": "completed", "final_stage_answered": True}
            session.active_stage += 1
        prompt_value = text_value
    if action != "final_reflection":
        # The shared gateway applies the assigned/live profile for this response.
        await prepare_network_profile(PrepareIn(assignment_id=assignment.id, trace_id=session.trace_id), db, user)
        return await chat_stream(ChatIn(assignment_id=assignment.id, trace_id=session.trace_id,
            prompt=prompt_value, client_metadata={"study_task_action": action,
            "study_task_stage": session.active_stage,
            "study_task_answered_stage": answered_stage}), db, user)
    await db.commit()


@app.post("/api/participant/traces",status_code=201)
async def create_trace(body: dict, db: AsyncSession=Depends(get_db), user: User=Depends(current_user)):
    if user.role!="participant" or not user.consent_at or user.consent_version!=settings.consent_version:
        raise HTTPException(403,"Current study consent is required")
    aid=body.get("assignment_id")
    assignment=await db.get(Assignment,aid)
    if not assignment or assignment.participant_id!=user.id: raise HTTPException(404,"Assignment not found")
    if assignment.status=="completed":
        raise HTTPException(409,"This task has already been completed")
    existing_trace=(await db.scalars(select(Trace).where(Trace.assignment_id==aid)
                                     .order_by(Trace.started_at.desc()))).first()
    if existing_trace:
        return {"trace_id":existing_trace.id,"experiment_id":existing_trace.experiment_id,
                "task_id":existing_trace.task_id,"reused":True}
    task=await db.get(Task,assignment.task_id)
    trace=Trace(experiment_id=assignment.experiment_id,task_id=task.id,assignment_id=aid,
                participant_id=user.id,model_arm="llm",
                client_metadata=body.get("client_metadata",{}))
    db.add(trace); await db.flush()
    await record_event(db,trace.id,"trace_started",{"assignment_id":aid},participant_id=user.id)
    assignment.status="in_progress"
    if not assignment.started_at: assignment.started_at=utcnow()
    await db.commit()
    return {"trace_id":trace.id,"experiment_id":trace.experiment_id,"task_id":trace.task_id}

@app.post("/api/participant/events",status_code=202)
async def client_event(body: EventIn, db: AsyncSession=Depends(get_db), user: User=Depends(current_user)):
    trace=await db.get(Trace,body.trace_id)
    if not trace or trace.participant_id!=user.id: raise HTTPException(404,"Trace not found")
    await record_event(db,trace.id,body.event_type,body.payload,body.request_id,user.id,body.client_monotonic_ms)
    await db.commit()
    return {"accepted":True}

async def _persist_failure(request_id, trace_id, user_id, code, partial_text=""):
    async with SessionLocal() as db:
        row=await db.get(ChatRequest,request_id)
        if row:
            row.status="failed"; row.error_code=code; row.completed_at=utcnow()
            row.response_text=partial_text
            await record_event(db,trace_id,"request_failed",{"error_code":code,"partial_response_chars":len(partial_text)},request_id,user_id)
            await db.commit()

@app.post("/api/participant/prepare")
async def prepare_network_profile(body: PrepareIn, db: AsyncSession=Depends(get_db), user: User=Depends(current_user)):
    if user.role!="participant" or not user.consent_at or user.consent_version!=settings.consent_version:
        raise HTTPException(403,"Current study consent is required")
    assignment=await db.get(Assignment,body.assignment_id)
    trace=await db.get(Trace,body.trace_id)
    if not assignment or assignment.participant_id!=user.id or not trace or trace.participant_id!=user.id or trace.assignment_id!=assignment.id:
        raise HTTPException(404,"Assignment or trace not found")
    lock_name="qoe:gateway-network-profile"
    lock=redis_client.lock(lock_name,timeout=120,blocking=False)
    acquired=await lock.acquire(blocking=False)
    if not acquired:
        raise HTTPException(409,"The shared network-emulation gateway is currently reserved by another participant. Retry shortly.")
    prepared_key=f"qoe:prepared:{trace.id}"
    try:
        profile=(assignment.condition or {}).get("network_profile",{})
        ack=await apply_gateway_profile(profile)
        applied=bool(ack.get("applied", False)) if isinstance(ack,dict) else False
        has_impairment=any(float(profile.get(k,0) or 0) != 0
                           for k in ("latency_ms","jitter_ms","loss_pct","bandwidth_mbps"))
        if has_impairment and not applied:
            raise RuntimeError("GATEWAY_PROFILE_NOT_APPLIED")
        await redis_client.set(prepared_key,lock.local.token,ex=120)
        qdisc_start = ack.get("qdisc_counters") if isinstance(ack, dict) else None
        if qdisc_start:
            await redis_client.set(f"qoe:qdisc_start:{trace.id}", json.dumps(qdisc_start), ex=3600)
        await redis_client.set("qoe:active_trace", trace.id, ex=120)
        await redis_client.set("qoe:active_participant", user.id, ex=120)
        await redis_client.set(f"qoe:active_profile:{trace.id}", json.dumps(profile), ex=3600)
        await record_event(
            db,trace.id,
            "network_profile_applied" if applied else "baseline_only_no_gateway",
            {"network_profile":profile,"network_profile_applied":applied,
             "network_mode":"gateway-shaped" if applied else "baseline-only",
             "gateway_ack":ack,"qdisc_start_snapshot":qdisc_start,"lease_seconds":120},
            participant_id=user.id,
        )
        await db.commit()
        return {"prepared":True,"network_profile_applied":applied,
                "network_mode":"gateway-shaped" if applied else "baseline-only",
                "trace_id":trace.id,"lease_seconds":120}
    except Exception:
        await redis_client.delete(prepared_key, "qoe:active_trace", "qoe:active_participant",
                                  f"qoe:active_profile:{trace.id}")
        try: await lock.release()
        except RedisError: pass
        raise HTTPException(503,"Unable to prepare the assigned network profile")

@app.post("/api/chat/stream")
async def chat_stream(body: ChatIn, db: AsyncSession=Depends(get_db), user: User=Depends(current_user)):
    if user.role!="participant" or not user.consent_at or user.consent_version!=settings.consent_version:
        raise HTTPException(403,"Current study consent is required")
    if len(body.prompt)>settings.max_prompt_chars: raise HTTPException(413,"Prompt too long")
    assignment=await db.get(Assignment,body.assignment_id)
    trace=await db.get(Trace,body.trace_id)
    if not assignment or assignment.participant_id!=user.id or not trace or trace.participant_id!=user.id or trace.assignment_id!=assignment.id:
        raise HTTPException(404,"Assignment or trace not found")
    study_session = await db.scalar(select(StudyTaskSession).where(StudyTaskSession.trace_id == trace.id))
    study_task = await db.get(Task, assignment.task_id) if study_session else None
    study_stages = extract_task_stages(study_task.prompt or "") if study_task else []
    if study_session and (study_session.status != "active" or study_session.active_stage >= len(study_stages)):
        raise HTTPException(409, "Staged task is not in an active response stage")
    prepared_key=f"qoe:prepared:{trace.id}"
    lock_name="qoe:gateway-network-profile"
    lock_token=await redis_client.get(prepared_key)
    current_lock_token=await redis_client.get(lock_name)
    if not lock_token or lock_token!=current_lock_token:
        if not current_lock_token:
            try: await apply_gateway_profile({"latency_ms":0,"jitter_ms":0,"loss_pct":0,"bandwidth_mbps":0})
            except Exception: pass
        raise HTTPException(409,"Network profile lease missing or expired. Prepare the task again before sending.")
    arm = "llm"
    frozen_model = await db.scalar(select(ModelSnapshot).where(
        ModelSnapshot.experiment_id == assignment.experiment_id, ModelSnapshot.arm == "llm"))
    if frozen_model and (frozen_model.provider != settings.llm_provider or frozen_model.model_id != settings.llm_model):
        raise HTTPException(409, "This experiment was frozen with a different model. Create a new experiment for the Gemini-only deployment.")
    base_url, model = settings.llm_base_url, settings.llm_model
    provider = settings.llm_provider
    request_id=uid("req")
    row=ChatRequest(id=request_id,trace_id=trace.id,participant_id=user.id,prompt=body.prompt,
                    provider_model=model,status="queued")
    db.add(row)
    await record_event(db,trace.id,"request_queued",{"model_arm":arm,"provider":provider,"model":model,
        "network_profile":(assignment.condition or {}).get("network_profile",{}),
        "behaviour_profile":{k:v for k,v in ((assignment.condition or {}).get("behaviour_profile") or {}).items() if k != "system_prompt"},
        "study_task_stage":study_session.active_stage if study_session else None,
        "study_task_action":(body.client_metadata or {}).get("study_task_action")},request_id,user.id)
    await db.commit()
    network_lock_obj=redis_client.lock(lock_name,timeout=3600)
    network_lock_obj.local.token=lock_token
    try:
        await network_lock_obj.extend(3600,replace_ttl=True)
        await redis_client.expire("qoe:active_trace", 3600)
        await redis_client.expire("qoe:active_participant", 3600)
        await redis_client.expire(f"qoe:active_profile:{trace.id}", 3600)
    except RedisError:
        raise HTTPException(409,"Network profile lease expired; prepare the task again.")
    async def event_stream():
        start=time.perf_counter(); first=None; previous=None; gaps=[]; response_parts=[]; chunk_records=[]; response_bytes=0; response_chars=0; output_tokens=0; finish_reason=None
        try:
            await network_lock_obj.extend(3600,replace_ttl=True)
            yield f"event: metadata\ndata: {json.dumps({'request_id':request_id,'trace_id':trace.id,'provider':provider,'model':model,'model_arm':arm})}\n\n"
            queue_start=time.perf_counter()
            async with ACTIVE:
                queue_ms=(time.perf_counter()-queue_start)*1000
                async with SessionLocal() as session:
                    rr=await session.get(ChatRequest,request_id); rr.queue_time_ms=queue_ms; rr.status="running"
                    await record_event(session,trace.id,"inference_admitted",{"api_admission_queue_ms":queue_ms},request_id,user.id)
                    await session.commit()
                behaviour = (assignment.condition or {}).get("behaviour_profile") or {}
                behaviour_instruction = str(behaviour.get("system_prompt") or "").strip()
                messages = []
                if study_session and study_task and study_stages:
                    task_system = (build_stage_system_prompt(study_task.prompt, study_session.active_stage)
                        + "\n\nAPPLICATION-CONTROLLED STAGE: " + str(study_session.active_stage)
                        + ".\nOnly handle this stage. Respond to the participant's previous reasoning, "
                        "then present this stage's fixed question. Do not introduce future stages or ask "
                        "additional substantive questions. The stage number is authoritative.")
                    messages.append({"role": "system", "content": task_system})
                    messages.extend({"role": item["role"], "content": item["content"]}
                        for item in (study_session.transcript or [])[-40:]
                        if item.get("role") in {"user", "assistant"})
                if behaviour_instruction:
                    messages.append({"role": "system", "content":
                        "Apply this communication-style profile only. Do not alter task facts, task constraints, "
                        "reasoning standards, stage order, the fixed substantive question, or answer correctness. "
                        "Do not add any extra questions beyond the fixed question for the active stage. If a style cue "
                        "conflicts with the task's fixed-stage rules, the task rules take priority.\n" + behaviour_instruction})
                if body.prompt:
                    messages.append({"role": "user", "content": body.prompt})
                elif study_session and (body.client_metadata or {}).get("study_task_action") == "begin":
                    messages.append({"role": "user", "content": "Begin the task now."})

                provider_candidates = [{
                    "provider": settings.llm_provider,
                    "base_url": settings.llm_base_url,
                    "model": settings.llm_model,
                    "api_key": settings.llm_api_key,
                }]
                if (settings.llm_fallback_provider == "groq" and settings.llm_fallback_base_url
                        and settings.llm_fallback_model and settings.llm_fallback_api_key
                        and (settings.llm_fallback_base_url != settings.llm_base_url
                             or settings.llm_fallback_model != settings.llm_model)):
                    provider_candidates.append({
                        "provider": settings.llm_fallback_provider,
                        "base_url": settings.llm_fallback_base_url,
                        "model": settings.llm_fallback_model,
                        "api_key": settings.llm_fallback_api_key,
                    })

                actual_provider = provider_candidates[0]["provider"]
                actual_model = provider_candidates[0]["model"]
                timeout = httpx.Timeout(connect=15, read=300, write=30, pool=15)
                async with httpx.AsyncClient(timeout=timeout, verify=settings.inference_ca_bundle or True) as client:
                    for candidate_index, candidate in enumerate(provider_candidates):
                        actual_provider = candidate["provider"]
                        actual_model = candidate["model"]
                        payload = {
                            "model": actual_model,
                            "messages": messages,
                            "stream": True,
                            "max_tokens": settings.max_output_tokens,
                            "temperature": settings.temperature,
                            "top_p": settings.top_p,
                        }
                        if actual_provider.lower() != "gemini":
                            payload["stream_options"] = {"include_usage": True}
                            payload["seed"] = settings.inference_seed
                        provider_headers = {"Content-Type": "application/json"}
                        if candidate["api_key"]:
                            provider_headers["Authorization"] = f"Bearer {candidate['api_key']}"
                        try:
                            async with client.stream(
                                "POST", candidate["base_url"].rstrip("/") + "/chat/completions",
                                json=payload, headers=provider_headers
                            ) as resp:
                                if resp.status_code >= 400:
                                    # Do not persist provider response bodies: they may contain sensitive details.
                                    raise RuntimeError(f"INFERENCE_HTTP_{resp.status_code}")
                                async for line in resp.aiter_lines():
                                    if not line.startswith("data:"):
                                        continue
                                    raw = line[5:].strip()
                                    if raw == "[DONE]":
                                        break
                                    try:
                                        packet = json.loads(raw)
                                    except Exception:
                                        continue
                                    if packet.get("usage"):
                                        output_tokens = int(packet["usage"].get("completion_tokens") or output_tokens)
                                    choices = packet.get("choices") or []
                                    if not choices:
                                        continue
                                    choice = choices[0]
                                    delta = choice.get("delta") or {}
                                    content = delta.get("content")
                                    if content:
                                        now = time.perf_counter()
                                        if first is None:
                                            first = now
                                            TTFT.observe(first - start)
                                            ttft_ms = (first - start) * 1000
                                            async with SessionLocal() as session:
                                                rr = await session.get(ChatRequest, request_id)
                                                rr.ttft_ms = ttft_ms
                                                rr.first_token_at = utcnow()
                                                await record_event(session, trace.id, "first_output_received",
                                                    {"server_ttft_ms": ttft_ms, "provider": actual_provider,
                                                     "model": actual_model}, request_id, user.id)
                                                await session.commit()
                                        if previous is not None:
                                            gaps.append((now - previous) * 1000)
                                        previous = now
                                        response_parts.append(content)
                                        chunk_bytes = len(content.encode("utf-8"))
                                        response_bytes += chunk_bytes
                                        response_chars += len(content)
                                        chunk_records.append({
                                            "sequence": len(chunk_records) + 1,
                                            "arrival_ms": (now - start) * 1000,
                                            "inter_event_gap_ms": gaps[-1] if gaps else None,
                                            "bytes": chunk_bytes,
                                            "characters": len(content),
                                        })
                                        await network_lock_obj.extend(3600, replace_ttl=True)
                                        yield f"event: delta\ndata: {json.dumps({'request_id':request_id,'text':content,'sequence':len(response_parts),'received_monotonic_ms':(now-start)*1000})}\n\n"
                                    if choice.get("finish_reason"):
                                        finish_reason = choice["finish_reason"]

                            # A nominally successful but empty primary stream is treated as a
                            # provider failure so the configured fallback can be attempted.
                            if not response_parts:
                                raise RuntimeError("INFERENCE_EMPTY_STREAM")
                            break
                        except asyncio.CancelledError:
                            raise
                        except Exception as provider_error:
                            # Never restart a response after sending content to the participant.
                            if response_parts or candidate_index >= len(provider_candidates) - 1:
                                raise
                            failure_code = str(provider_error).split(":", 1)[0][:80]
                            next_candidate = provider_candidates[candidate_index + 1]
                            output_tokens = 0
                            finish_reason = None
                            async with SessionLocal() as session:
                                rr = await session.get(ChatRequest, request_id)
                                rr.provider_model = next_candidate["model"]
                                await record_event(session, trace.id, "provider_fallback_activated", {
                                    "primary_provider": candidate["provider"],
                                    "primary_model": candidate["model"],
                                    "fallback_provider": next_candidate["provider"],
                                    "fallback_model": next_candidate["model"],
                                    "primary_failure_code": failure_code,
                                    "fallback_policy": "before_first_output_only",
                                }, request_id, user.id)
                                await session.commit()
                            yield f"event: provider_fallback\ndata: {json.dumps({'request_id':request_id,'from_provider':candidate['provider'],'from_model':candidate['model'],'to_provider':next_candidate['provider'],'to_model':next_candidate['model'],'reason_code':failure_code})}\n\n"
                            continue
                end=time.perf_counter(); e2e=(end-start)*1000
                itl=(sum(gaps)/len(gaps)) if gaps else None
                tpot=(e2e-(first-start)*1000)/(max(output_tokens-1,1)) if first and output_tokens>1 else None
                STREAM_E2E.observe(e2e/1000)
                final_text="".join(response_parts)
                async with SessionLocal() as session:
                    rr=await session.get(ChatRequest,request_id)
                    rr.response_text=final_text; rr.status="completed"; rr.finish_reason=finish_reason
                    rr.provider_model=actual_model
                    rr.e2e_latency_ms=e2e; rr.itl_mean_ms=itl; rr.tpot_ms=tpot
                    staged = await session.scalar(select(StudyTaskSession).where(StudyTaskSession.trace_id == trace.id))
                    if staged:
                        history = list(staged.transcript or [])
                        stage_no = staged.active_stage
                        action_name = (body.client_metadata or {}).get("study_task_action", "continue")
                        if body.prompt and action_name != "begin":
                            user_stage = (body.client_metadata or {}).get("study_task_answered_stage", stage_no)
                            history.append({"role": "user", "content": body.prompt, "stage": user_stage, "action": action_name})
                        history.append({"role": "assistant", "content": final_text, "stage": stage_no})
                        staged.transcript = history
                    rr.output_tokens=output_tokens; rr.chunk_count=len(chunk_records)
                    rr.response_bytes=response_bytes; rr.response_chars=response_chars; rr.completed_at=utcnow()
                    await record_event(session,trace.id,"stream_chunk_summary",{
                        "chunk_count":len(chunk_records),"response_bytes":response_bytes,
                        "response_chars":response_chars,"chunk_events":chunk_records
                    },request_id,user.id)
                    await record_event(session,trace.id,"request_completed",{
                        "server_ttft_ms":rr.ttft_ms,"mean_inter_stream_event_gap_ms":itl,"tpot_ms":tpot,
                        "api_admission_queue_ms":rr.queue_time_ms,"server_e2e_latency_ms":e2e,
                        "output_tokens":output_tokens,"finish_reason":finish_reason,
                        "provider":actual_provider,"model":actual_model,
                        "itl_measurement":"inter-SSE-output event gaps; token-level only when provider emits one token per event",
                        "tpot_measurement":"post-first-output stream duration divided by provider completion tokens minus one; includes transport/backpressure and is not pure engine TPOT"
                    },request_id,user.id)
                    await session.commit()
                yield f"event: completed\ndata: {json.dumps({'request_id':request_id,'trace_id':trace.id,'server_ttft_ms':(first-start)*1000 if first else None,'itl_mean_ms':itl,'tpot_ms':tpot,'queue_time_ms':queue_ms,'server_e2e_latency_ms':e2e,'output_tokens':output_tokens,'chunk_count':len(chunk_records),'response_bytes':response_bytes,'response_chars':response_chars,'finish_reason':finish_reason,'provider':actual_provider,'model':actual_model,'itl_measurement':'inter-SSE-output event gaps; token-level only when provider emits one token per event','tpot_measurement':'end-to-end post-first-output estimate, not pure engine TPOT','status':'completed'})}\n\n"
        except asyncio.CancelledError:
            await _persist_failure(request_id,trace.id,user.id,"CLIENT_CANCELLED","".join(response_parts))
            raise
        except Exception as exc:
            code=str(exc).split(":")[0][:80]
            await _persist_failure(request_id,trace.id,user.id,code,"".join(response_parts))
            yield f"event: error\ndata: {json.dumps({'request_id':request_id,'trace_id':trace.id,'error':'Inference request failed','error_code':code})}\n\n"
        finally:
            current_token=await redis_client.get(lock_name)
            if current_token==lock_token:
                end_stats=None; status_error=None
                try: end_stats=await get_gateway_status()
                except Exception as exc: status_error=type(exc).__name__
                try:
                    start_raw = await redis_client.get(f"qoe:qdisc_start:{trace.id}")
                    start_snapshot = json.loads(start_raw) if start_raw else None
                    end_snapshot = end_stats.get("qdisc_counters") if isinstance(end_stats, dict) else None
                    qdisc_measurement = calculate_qdisc_deltas(start_snapshot, end_snapshot)
                    async with SessionLocal() as session:
                        event_type = "network_qdisc_measurement" if qdisc_measurement.get("available") else "network_qdisc_measurement_unavailable"
                        await record_event(session,trace.id,event_type,
                            {**qdisc_measurement,"start_snapshot":start_snapshot,"end_snapshot":end_snapshot,
                             "gateway_status_error":status_error,
                             "measurement_window":"profile_applied_to_stream_end_before_baseline_reset"},request_id,user.id)
                        await session.commit()
                except Exception as measurement_error:
                    try:
                        async with SessionLocal() as session:
                            await record_event(session,trace.id,"network_qdisc_measurement_failed",
                                {"error_type":type(measurement_error).__name__,"gateway_status_error":status_error},request_id,user.id)
                            await session.commit()
                    except Exception:
                        pass
                try:
                    reset_ack=await apply_gateway_profile({"latency_ms":0,"jitter_ms":0,"loss_pct":0,"bandwidth_mbps":0})
                    async with SessionLocal() as session:
                        await record_event(session,trace.id,"network_profile_reset",
                            {"profile":"baseline","gateway_end_stats":end_stats,"gateway_status_error":status_error,
                             "gateway_reset_ack":reset_ack},request_id,user.id)
                        await session.commit()
                except Exception as reset_error:
                    try:
                        async with SessionLocal() as session:
                            await record_event(session,trace.id,"network_profile_reset_failed",
                                {"error_type":type(reset_error).__name__,"gateway_status_error":status_error},request_id,user.id)
                            await session.commit()
                    except Exception:
                        pass
                finally:
                    try:
                        await redis_client.delete(f"qoe:qdisc_start:{trace.id}")
                        await redis_client.delete(f"qoe:active_profile:{trace.id}")
                        if await redis_client.get("qoe:active_trace") == trace.id:
                            await redis_client.delete("qoe:active_trace", "qoe:active_participant")
                        await redis_client.delete(prepared_key)
                    except RedisError:
                        pass
                    try: await network_lock_obj.release()
                    except RedisError: pass
            else:
                await redis_client.delete(prepared_key)
    return StreamingResponse(event_stream(),media_type="text/event-stream",
        headers={"Cache-Control":"no-cache, no-transform","X-Accel-Buffering":"no","X-Request-ID":request_id,"X-Trace-ID":trace.id})

@app.get("/api/protocol/consent")
async def consent_information():
    return {**CONSENT_SUMMARY,"version":settings.consent_version}

@app.post("/api/participant/consent")
async def accept_consent(body: ConsentIn, db: AsyncSession=Depends(get_db), user: User=Depends(current_user)):
    if user.role!="participant": raise HTTPException(403,"Participant role required")
    if not body.accepted: raise HTTPException(422,"Explicit consent acceptance is required")
    if body.consent_version!=settings.consent_version: raise HTTPException(409,"Consent version changed; reload the consent page")
    user.consent_at=utcnow(); user.consent_version=body.consent_version
    await db.commit()
    return {"accepted":True,"consent_version":user.consent_version,"consent_at":user.consent_at.isoformat()}

@app.post("/api/participant/withdraw")
async def withdraw_participation(response: Response, db: AsyncSession=Depends(get_db), user: User=Depends(current_user)):
    if user.role!="participant": raise HTTPException(403,"Participant role required")
    user.active=False; user.consent_withdrawn_at=utcnow()
    await db.commit()
    response.delete_cookie("qoe_access",path="/")
    response.delete_cookie("qoe_csrf",path="/")
    return {"withdrawn":True,"message":"Further study access is disabled. Data retention/deletion follows the approved consent and institutional policy."}

@app.post("/api/participant/questionnaires/batch", status_code=201)
async def submit_questionnaire_batch(body: dict, db: AsyncSession=Depends(get_db), user: User=Depends(current_user)):
    trace_id=body.get("trace_id")
    instruments=body.get("instruments")
    trace=await db.get(Trace,trace_id) if trace_id else None
    if not trace or trace.participant_id!=user.id:
        raise HTTPException(404,"Trace not found")
    if not isinstance(instruments,dict) or set(instruments)!={"p852_aligned_supplemental","nasa_tlx_raw"}:
        raise HTTPException(422,"Both QoE and NASA-TLX answers are required")
    qoe=instruments["p852_aligned_supplemental"]; tlx=instruments["nasa_tlx_raw"]
    qoe_keys=[x["key"] for x in P852_QOE["items"]]
    tlx_keys=[x["key"] for x in NASA_TLX["dimensions"]]
    if not isinstance(qoe,dict) or set(qoe)!=set(qoe_keys):
        raise HTTPException(422,"All QoE items are required")
    if not isinstance(tlx,dict) or set(tlx)!=set(tlx_keys):
        raise HTTPException(422,"All six NASA-TLX ratings are required")
    try:
        qv=[int(qoe[k]) for k in qoe_keys]; tv=[float(tlx[k]) for k in tlx_keys]
    except (TypeError,ValueError):
        raise HTTPException(422,"Questionnaire answers must be numeric")
    if any(v<1 or v>5 for v in qv): raise HTTPException(422,"QoE ratings must be 1–5")
    if any(v<0 or v>100 for v in tv): raise HTTPException(422,"NASA-TLX ratings must be 0–100")
    existing=(await db.scalars(select(Questionnaire).where(Questionnaire.trace_id==trace.id,
        Questionnaire.instrument.in_(["p852_aligned_supplemental","nasa_tlx_raw"])))).all()
    if existing: raise HTTPException(409,"Questionnaires already exist for this trace; duplicate submission prevented")
    assignment=await db.get(Assignment,trace.assignment_id)
    staged_session=await db.scalar(select(StudyTaskSession).where(StudyTaskSession.trace_id==trace.id))
    if staged_session and staged_session.status!="completed":
        raise HTTPException(409,"Complete all fixed task stages and the final reflection before submitting questionnaires")
    try:
        db.add(Questionnaire(trace_id=trace.id,participant_id=user.id,instrument="p852_aligned_supplemental",answers=qoe,score=sum(qv)/len(qv)))
        db.add(Questionnaire(trace_id=trace.id,participant_id=user.id,instrument="nasa_tlx_raw",answers=tlx,score=sum(tv)/len(tv)))
        await record_event(db,trace.id,"questionnaire_submitted",{"instrument":"p852_aligned_supplemental"},participant_id=user.id)
        await record_event(db,trace.id,"questionnaire_submitted",{"instrument":"nasa_tlx_raw"},participant_id=user.id)
        if assignment:
            assignment.status="completed"; assignment.completed_at=utcnow()
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return {"accepted":True,"instruments":["p852_aligned_supplemental","nasa_tlx_raw"],"assignment_completed":bool(assignment)}

@app.get("/api/protocol/questionnaires")
async def questionnaires(user: User=Depends(current_user)):
    return {"nasa_tlx":NASA_TLX,"p852_aligned_qoe":P852_QOE}

@app.post("/api/participant/questionnaires",status_code=201)
async def submit_questionnaire(body: QuestionnaireIn, db: AsyncSession=Depends(get_db), user: User=Depends(current_user)):
    trace=await db.get(Trace,body.trace_id)
    if not trace or trace.participant_id!=user.id: raise HTTPException(404,"Trace not found")
    if body.instrument=="nasa_tlx_raw":
        keys=[x["key"] for x in NASA_TLX["dimensions"]]
        if set(body.answers)!=set(keys): raise HTTPException(422,"All six NASA-TLX ratings are required")
        vals=[float(body.answers[k]) for k in keys]
        if any(v<0 or v>100 for v in vals): raise HTTPException(422,"NASA-TLX ratings must be 0â€“100")
        score=sum(vals)/6
    elif body.instrument=="p852_aligned_supplemental":
        keys=[x["key"] for x in P852_QOE["items"]]
        if set(body.answers)!=set(keys): raise HTTPException(422,"All QoE items are required")
        vals=[int(body.answers[k]) for k in keys]
        if any(v<1 or v>5 for v in vals): raise HTTPException(422,"QoE ratings must be 1â€“5")
        score=sum(vals)/len(vals)
    else: raise HTTPException(422,"Unknown instrument")
    db.add(Questionnaire(trace_id=trace.id,participant_id=user.id,instrument=body.instrument,answers=body.answers,score=score))
    await record_event(db,trace.id,"questionnaire_submitted",{"instrument":body.instrument,"score":score},participant_id=user.id)
    await db.flush()
    completed_instruments=(await db.scalars(select(Questionnaire.instrument).where(Questionnaire.trace_id==trace.id))).all()
    if {"nasa_tlx_raw","p852_aligned_supplemental"}.issubset(set(completed_instruments)):
        assignment=await db.get(Assignment,trace.assignment_id)
        assignment.status="completed"; assignment.completed_at=utcnow()
    await db.commit()
    return {"accepted":True,"instrument":body.instrument,"score":score}

@app.post("/api/admin/scorers",status_code=201)
async def create_scorer(body: ParticipantCreate, db: AsyncSession=Depends(get_db), admin: User=Depends(admin_user)):
    if await db.scalar(select(User).where(User.username==body.username)):
        raise HTTPException(409,"Username already exists")
    user=User(username=body.username,password_hash=hash_password(body.password),role="scorer",
              participant_code=f"S-{uuid.uuid4().hex[:10].upper()}",active=True)
    db.add(user); await db.commit(); await db.refresh(user)
    return {"id":user.id,"username":user.username,"role":"scorer"}

@app.post("/api/admin/rubric-scores",status_code=201)
async def score_rubric(body: RubricScoreIn, db: AsyncSession=Depends(get_db), admin: User=Depends(current_user)):
    if admin.role not in {"admin","scorer"}: raise HTTPException(403,"Scorer role required")
    trace=await db.get(Trace,body.trace_id)
    if not trace: raise HTTPException(404,"Trace not found")
    task=await db.get(Task,trace.task_id)
    existing=await db.scalar(select(RubricScore).where(RubricScore.trace_id==trace.id,RubricScore.scorer_id==admin.id))
    if existing: raise HTTPException(409,"This scorer has already rated this trace")
    criteria={x["criterion"]:x["weight"] for x in task.rubric}
    if set(body.criterion_scores)!=set(criteria): raise HTTPException(422,"Scores must cover every rubric criterion")
    if any(not 0<=float(v)<=100 for v in body.criterion_scores.values()): raise HTTPException(422,"Each criterion score must be 0â€“100")
    weighted=sum(float(body.criterion_scores[k])*criteria[k] for k in criteria)/sum(criteria.values())
    row=RubricScore(trace_id=trace.id,scorer_id=admin.id,criterion_scores=body.criterion_scores,total_score=weighted,blinded=True)
    db.add(row); await db.commit()
    return {"score_id":row.id,"weighted_score":weighted}

@app.get("/api/admin/network/profiles")
async def get_network_profiles(admin: User=Depends(admin_user)):
    raw = await redis_client.get("qoe:configured_network_profiles")
    try: profiles = json.loads(raw) if raw else NETWORK_PROFILES
    except (TypeError, json.JSONDecodeError): profiles = NETWORK_PROFILES
    return {"profiles": profiles}


@app.post("/api/admin/network/profiles")
async def save_network_profiles(body: dict, admin: User=Depends(admin_user)):
    profiles = body.get("profiles")
    if not isinstance(profiles, list) or not profiles:
        raise HTTPException(422, "Provide at least one network profile")
    bounds = {"latency_ms":(0,2000),"jitter_ms":(0,500),"loss_pct":(0,30),"bandwidth_mbps":(0,1000),"word_delay_ms":(0,10000)}
    names=set(); cleaned=[]
    for item in profiles:
        if not isinstance(item,dict) or not str(item.get("name","")).strip():
            raise HTTPException(422,"Every network profile requires a name")
        name=str(item["name"]).strip()
        if name in names: raise HTTPException(422,"Network profile names must be unique")
        names.add(name); row={"name":name}
        for key,(low,high) in bounds.items():
            try: value=float(item.get(key,0) or 0)
            except (TypeError,ValueError): raise HTTPException(422,f"{key} must be numeric")
            if not math.isfinite(value) or not low <= value <= high: raise HTTPException(422,f"{key} must be a finite number between {low} and {high}")
            row[key]=value
        cleaned.append(row)
    await redis_client.set("qoe:configured_network_profiles",json.dumps(cleaned))
    return {"saved":len(cleaned),"profiles":cleaned}


@app.get("/api/admin/network/active")
async def active_network_session(db: AsyncSession=Depends(get_db), admin: User=Depends(admin_user)):
    active_stream_trace_id = await redis_client.get("qoe:active_trace")
    stream_lock_held = bool(await redis_client.exists("qoe:gateway-network-profile"))
    trace = None
    if active_stream_trace_id and stream_lock_held:
        trace = await db.get(Trace, active_stream_trace_id)
    if trace is None:
        # Keep the task selectable between streamed responses, while questionnaires
        # are still pending. This enables a profile change to affect the next turn.
        trace = (await db.scalars(
            select(Trace).join(Assignment, Assignment.id == Trace.assignment_id)
            .where(Assignment.status == "in_progress")
            .order_by(Trace.started_at.desc())
        )).first()
    if not trace:
        return {"active": False, "streaming": False,
                "message": "No participant task is currently in progress."}
    assignment = await db.get(Assignment, trace.assignment_id)
    participant = await db.get(User, trace.participant_id)
    raw = await redis_client.get(f"qoe:active_profile:{trace.id}")
    condition = dict(assignment.condition or {}) if assignment else {}
    current_profile = json.loads(raw) if raw else condition.get("network_profile")
    return {"active": True, "streaming": bool(stream_lock_held and active_stream_trace_id == trace.id),
            "trace_id": trace.id, "assignment_id": assignment.id if assignment else None,
            "participant_code": participant.participant_code if participant else None,
            "task_id": trace.task_id, "current_profile": current_profile}


@app.post("/api/admin/network/live-profile")
async def update_active_network_profile(body: LiveNetworkProfileIn, db: AsyncSession=Depends(get_db),
                                        admin: User=Depends(admin_user)):
    """Change the shared gateway profile during a stream or between turns of an active task."""
    if not settings.gateway_control_url or not gateway_token_value():
        raise HTTPException(503, "Gateway controller is not configured.")
    limits = {"latency_ms": (0, 2000), "jitter_ms": (0, 500), "loss_pct": (0, 30),
              "bandwidth_mbps": (0, 1000)}
    profile = {"name": body.name, "latency_ms": body.latency_ms, "jitter_ms": body.jitter_ms,
               "loss_pct": body.loss_pct, "bandwidth_mbps": body.bandwidth_mbps}
    for key, (low, high) in limits.items():
        if not low <= float(profile[key]) <= high:
            raise HTTPException(422, f"{key} must be between {low} and {high}")

    active_stream_trace_id = await redis_client.get("qoe:active_trace")
    stream_lock_held = bool(await redis_client.exists("qoe:gateway-network-profile"))
    trace_id = body.trace_id or (active_stream_trace_id if stream_lock_held else None)
    if not trace_id:
        candidate = (await db.scalars(
            select(Trace).join(Assignment, Assignment.id == Trace.assignment_id)
            .where(Assignment.status == "in_progress")
            .order_by(Trace.started_at.desc())
        )).first()
        trace_id = candidate.id if candidate else None
    if not trace_id:
        raise HTTPException(409, "No participant task is currently in progress.")
    trace = await db.get(Trace, trace_id)
    if not trace:
        raise HTTPException(404, "Active participant trace not found.")
    assignment = await db.get(Assignment, trace.assignment_id)
    if not assignment or assignment.status != "in_progress":
        raise HTTPException(409, "The selected participant task is no longer in progress.")

    previous_raw = await redis_client.get(f"qoe:active_profile:{trace_id}")
    previous = json.loads(previous_raw) if previous_raw else (assignment.condition or {}).get("network_profile")
    same_active_stream = bool(stream_lock_held and active_stream_trace_id == trace_id)
    other_stream_active = bool(stream_lock_held and active_stream_trace_id != trace_id)
    before = None
    after = None
    ack = None
    applied_now = False
    lock = None

    try:
        if same_active_stream:
            # The participant's stream already owns the global gateway lease.
            before = await get_gateway_status()
            ack = await apply_gateway_profile(profile)
            after = await get_gateway_status()
            applied_now = bool(isinstance(ack, dict) and ack.get("applied"))
        elif other_stream_active:
            # Do not disturb another participant's in-flight response. Persist this
            # task's profile so its next response applies it in prepare_network_profile.
            ack = {"applied": False, "reason": "another participant stream currently owns the shared gateway",
                   "will_apply_on_next_response": True}
        else:
            lock = redis_client.lock("qoe:gateway-network-profile", timeout=30, blocking=False)
            if not await lock.acquire(blocking=False):
                raise HTTPException(409, "The shared gateway is busy. Retry the profile change.")
            before = await get_gateway_status()
            ack = await apply_gateway_profile(profile)
            after = await get_gateway_status()
            applied_now = bool(isinstance(ack, dict) and ack.get("applied"))
            if not applied_now:
                raise RuntimeError("Gateway did not acknowledge the new profile")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(503, f"Gateway profile update failed: {type(exc).__name__}")
    finally:
        if lock is not None:
            try:
                await lock.release()
            except RedisError:
                pass

    # Persist the selected task's new condition so the next request uses it even
    # when this change was made between response streams.
    condition = dict(assignment.condition or {})
    condition["network_profile"] = profile
    assignment.condition = condition
    await redis_client.set(f"qoe:active_profile:{trace_id}", json.dumps(profile), ex=3600)
    event_type = "network_profile_changed_during_stream" if same_active_stream else "network_profile_changed_during_task"
    await record_event(db, trace.id, event_type, {
        "previous_configured_profile": previous, "new_configured_profile": profile,
        "gateway_ack": ack, "gateway_status_before": before, "gateway_status_after": after,
        "applied_immediately": applied_now,
        "will_apply_on_next_response": not applied_now,
        "applied_at": utcnow().isoformat(),
        "measurement_note": "Configured profile, gateway acknowledgement and measured network telemetry are stored separately."
    }, participant_id=trace.participant_id)
    await db.commit()
    return {"saved": True, "applied": applied_now, "will_apply_on_next_response": not applied_now,
            "trace_id": trace.id, "profile": profile, "gateway_ack": ack, "gateway_status": after}


@app.post("/api/admin/gateway/reset")
async def reset_gateway(admin: User=Depends(admin_user)):
    lock=redis_client.lock("qoe:gateway-network-profile",timeout=30,blocking=False)
    if not await lock.acquire(blocking=False):
        raise HTTPException(409,"Gateway is currently leased by a participant request")
    try:
        ack=await apply_gateway_profile({"latency_ms":0,"jitter_ms":0,"loss_pct":0,"bandwidth_mbps":0})
        applied=bool(ack.get("applied", True)) if isinstance(ack,dict) else True
        return {"reset":applied,"profile":"baseline","gateway_ack":ack}
    finally:
        try: await lock.release()
        except RedisError: pass

@app.get("/api/admin/deployment-status")
async def admin_deployment_status(admin: User=Depends(admin_user)):
    gateway_url_configured = bool(settings.gateway_control_url)
    gateway_auth_configured = bool(gateway_token_value())
    gateway_configured = gateway_url_configured and gateway_auth_configured
    gateway_status = None
    gateway_error = None
    if gateway_configured:
        try:
            gateway_status = await get_gateway_status()
        except Exception as exc:
            gateway_error = type(exc).__name__
    gateway_reachable = gateway_configured and gateway_status is not None
    gateway_reason = ("ready" if gateway_reachable else
        "missing_control_url" if not gateway_url_configured else
        "missing_controller_credential" if not gateway_auth_configured else
        "controller_unreachable")
    return {
        "gateway_configured": gateway_configured,
        "gateway_url_configured": gateway_url_configured,
        "gateway_auth_configured": gateway_auth_configured,
        "gateway_reason": gateway_reason,
        "network_impairment_enabled": gateway_reachable,
        "network_mode": "shared-app-network-namespace-gateway" if gateway_reachable else "baseline-only",
        "network_scope": "single-laptop Docker/WSL2 virtual interfaces; not a physical two-NIC external gateway",
        "require_gateway": settings.require_gateway,
        "gateway_status": gateway_status,
        "gateway_status_error": gateway_error,
        "llm_provider": settings.llm_provider,
        "llm_model": settings.llm_model,
        "llm_primary_ready": bool(settings.llm_api_key and settings.llm_base_url and settings.llm_model),
        "llm_fallback_provider": settings.llm_fallback_provider,
        "llm_fallback_model": settings.llm_fallback_model,
        "llm_fallback_ready": bool(settings.llm_fallback_api_key and settings.llm_fallback_base_url and settings.llm_fallback_model),
    }

@app.get("/api/admin/study-assets")
async def admin_study_assets(admin: User=Depends(admin_user)):
    try:
        return asset_status()
    except Exception as exc:
        raise HTTPException(422, f"Study asset validation failed: {type(exc).__name__}")


@app.get("/api/admin/summary")
async def admin_summary(db: AsyncSession=Depends(get_db), admin: User=Depends(admin_user)):
    return {
      "participants":await db.scalar(select(func.count(User.id)).where(User.role=="participant")),
      "experiments":await db.scalar(select(func.count(Experiment.id))),
      "assignments":await db.scalar(select(func.count(Assignment.id))),
      "traces":await db.scalar(select(func.count(Trace.id))),
      "requests":await db.scalar(select(func.count(ChatRequest.id))),
      "questionnaires":await db.scalar(select(func.count(Questionnaire.id)))
    }

@app.post("/api/admin/analytics/network/clear-session")
async def clear_network_analytics_session(admin: User=Depends(admin_user)):
    """Start a fresh network analytics window without deleting historical study data."""
    started_at = utcnow().isoformat()
    await redis_client.set("qoe:network_analytics_started_at", started_at)
    return {"cleared": True, "session_started_at": started_at,
            "historical_records_preserved": True,
            "message": "Network analytics now starts from this timestamp. Historical requests and study records remain available in exports."}


@app.get("/api/admin/analytics")
async def admin_analytics(db: AsyncSession=Depends(get_db), admin: User=Depends(admin_user)):
    session_started_raw = await redis_client.get("qoe:network_analytics_started_at")
    try:
        session_started_at = datetime.fromisoformat(session_started_raw) if session_started_raw else None
    except (TypeError, ValueError):
        session_started_at = None
    request_rows = (await db.execute(
        select(ChatRequest, Trace, Assignment)
        .join(Trace, ChatRequest.trace_id == Trace.id)
        .join(Assignment, Trace.assignment_id == Assignment.id)
        .order_by(ChatRequest.started_at)
    )).all()
    if session_started_at:
        request_rows = [(request, trace, assignment) for request, trace, assignment in request_rows
                        if request.started_at and request.started_at >= session_started_at]
    ttft = [float(r.ttft_ms) for r, _, _ in request_rows if r.ttft_ms is not None]
    e2e = [float(r.e2e_latency_ms) for r, _, _ in request_rows if r.e2e_latency_ms is not None]
    rates = [float(r.output_tokens) / (float(r.e2e_latency_ms) / 1000.0)
             for r, _, _ in request_rows if r.output_tokens and r.e2e_latency_ms and r.e2e_latency_ms > 0]
    groups = {}
    for req, trace, assignment in request_rows:
        condition = (assignment.condition or {}).get("network_profile", {}).get("name", "unspecified")
        bucket = groups.setdefault(condition, {"ttft": [], "e2e": [], "rates": [], "requests": 0})
        bucket["requests"] += 1
        if req.ttft_ms is not None: bucket["ttft"].append(float(req.ttft_ms))
        if req.e2e_latency_ms is not None: bucket["e2e"].append(float(req.e2e_latency_ms))
        if req.output_tokens and req.e2e_latency_ms and req.e2e_latency_ms > 0:
            bucket["rates"].append(float(req.output_tokens) / (float(req.e2e_latency_ms) / 1000.0))
    qrows = (await db.scalars(select(Questionnaire))).all()
    probe_query = select(Event).where(Event.event_type == "https_rtt_probe")
    if session_started_at:
        probe_query = probe_query.where(Event.occurred_at >= session_started_at)
    probe_events = (await db.scalars(probe_query)).all()
    rtt_values = [float((event.payload or {}).get("rtt_ms")) for event in probe_events
                  if isinstance((event.payload or {}).get("rtt_ms"), (int, float))]
    goodput_query = select(Event).where(Event.event_type == "http_goodput_probe")
    if session_started_at:
        goodput_query = goodput_query.where(Event.occurred_at >= session_started_at)
    goodput_events = (await db.scalars(goodput_query)).all()
    goodput_values = [float((event.payload or {}).get("measured_http_goodput_mbps"))
                      for event in goodput_events
                      if isinstance((event.payload or {}).get("measured_http_goodput_mbps"), (int, float))]
    rtt_mean = round(sum(rtt_values) / len(rtt_values), 2) if rtt_values else None
    rtt_sd = None
    if len(rtt_values) > 1:
        rtt_sd = round((sum((value - sum(rtt_values) / len(rtt_values)) ** 2 for value in rtt_values) / len(rtt_values)) ** 0.5, 2)
    distribution = {}
    for questionnaire in qrows:
        if questionnaire.instrument not in {"p852_aligned_supplemental", "qoe"}:
            continue
        for key, value in (questionnaire.answers or {}).items():
            if isinstance(value, (int, float)):
                distribution.setdefault(key, []).append(float(value))
    def mean(values):
        return round(sum(values) / len(values), 2) if values else None
    return {
        "summary": {
            "participants": await db.scalar(select(func.count(User.id)).where(User.role == "participant")),
            "experiments": await db.scalar(select(func.count(Experiment.id))),
            "assignments": await db.scalar(select(func.count(Assignment.id))),
            "traces": await db.scalar(select(func.count(Trace.id))),
            "requests": len(request_rows),
            "questionnaires": len(qrows),
        },
        "completed_requests": sum(1 for r, _, _ in request_rows if r.status == "completed"),
        "mean_ttft_ms": mean(ttft),
        "mean_e2e_ms": mean(e2e),
        "mean_tokens_per_second": mean(rates),
        "mean_https_rtt_ms": rtt_mean,
        "https_rtt_variation_sd_ms": rtt_sd,
        "https_rtt_probe_samples": len(rtt_values),
        "mean_measured_http_goodput_mbps": round(sum(goodput_values) / len(goodput_values), 3) if goodput_values else None,
        "http_goodput_probe_samples": len(goodput_values),
        "network_session_started_at": session_started_at.isoformat() if session_started_at else None,
        "network_session_request_count": len(request_rows),
        "by_network": [{
            "condition": name, "requests": data["requests"],
            "mean_ttft_ms": mean(data["ttft"]), "mean_e2e_ms": mean(data["e2e"]),
            "mean_tokens_per_second": mean(data["rates"])
        } for name, data in sorted(groups.items())],
        "qoe_distribution": {key: mean(values) for key, values in distribution.items()},
        "measurement_note": "Server TTFT includes API admission-queue wait. Output rate is estimated from recorded output_tokens divided by end-to-end latency; it is not provider-authoritative. HTTPS RTT probes measure browser-to-lab health-endpoint round trips, not packet-level jitter or RTT to the LLM provider."
    }


@app.get("/api/admin/export/study.xlsx")
async def export_study_workbook(
    experiment_id: str | None = None,
    task_id: str | None = None,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(admin_user)
):
    from io import BytesIO
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from fastapi.responses import Response

    traces = (await db.scalars(select(Trace).order_by(Trace.started_at))).all()
    if experiment_id:
        traces = [t for t in traces if t.experiment_id == experiment_id]
    if task_id:
        traces = [t for t in traces if t.task_id == task_id]
    trace_ids = {t.id for t in traces}
    people = (await db.scalars(select(User))).all()
    participant_codes = {u.id: (u.participant_code or "STAFF") for u in people}
    requests = (await db.scalars(select(ChatRequest).order_by(ChatRequest.started_at))).all()
    requests = [r for r in requests if r.trace_id in trace_ids]
    events = (await db.scalars(select(Event).order_by(Event.occurred_at))).all()
    events = [e for e in events if e.trace_id in trace_ids]
    questionnaires = (await db.scalars(select(Questionnaire).order_by(Questionnaire.submitted_at))).all()
    questionnaires = [q for q in questionnaires if q.trace_id in trace_ids]

    wb = Workbook()
    ws = wb.active
    ws.title = "Requests"
    qdisc_events = {e.request_id: (e.payload or {}) for e in events
                    if e.event_type == "network_qdisc_measurement" and e.request_id}
    ws.append(["request_id", "trace_id", "participant_code", "model", "status", "participant_prompt",
               "participant_prompt_chars", "AI_response", "AI_response_chars", "TTFT_ms",
               "ITL_mean_ms", "TPOT_ms", "queue_time_ms", "E2E_ms", "output_tokens",
               "chunk_count", "response_bytes", "finish_reason", "WAN_qdisc_deltas_json",
               "IFB_qdisc_deltas_json", "qdisc_measurement_window", "started_at", "completed_at"])
    for req in requests:
        trace = next((t for t in traces if t.id == req.trace_id), None)
        ws.append([req.id, req.trace_id, participant_codes.get(req.participant_id, "UNKNOWN"),
                   req.provider_model, req.status, req.prompt, len(req.prompt or ""), req.response_text,
                   req.response_chars, req.ttft_ms, req.itl_mean_ms, req.tpot_ms,
                   req.queue_time_ms, req.e2e_latency_ms, req.output_tokens, req.chunk_count,
                   req.response_bytes, req.finish_reason,
                   json.dumps(qdisc_events.get(req.id, {}).get("wan_qdisc_deltas"), ensure_ascii=False),
                   json.dumps(qdisc_events.get(req.id, {}).get("ifb_qdisc_deltas"), ensure_ascii=False),
                   qdisc_events.get(req.id, {}).get("measurement_window"),
                   req.started_at.isoformat() if req.started_at else None,
                   req.completed_at.isoformat() if req.completed_at else None])
    ev = wb.create_sheet("Event Ledger")
    ev.append(["event_id", "trace_id", "request_id", "participant_code", "event_type", "occurred_at", "client_monotonic_ms", "payload_json"])
    for event in events:
        ev.append([event.id, event.trace_id, event.request_id,
                   participant_codes.get(event.participant_id, "UNKNOWN"), event.event_type,
                   event.occurred_at.isoformat() if event.occurred_at else None,
                   event.client_monotonic_ms, json.dumps(event.payload or {}, ensure_ascii=False)])
    qws = wb.create_sheet("Questionnaires")
    qws.append(["questionnaire_id", "trace_id", "participant_code", "instrument", "answers_json", "score", "submitted_at"])
    for q in questionnaires:
        qws.append([q.id, q.trace_id, participant_codes.get(q.participant_id, "UNKNOWN"),
                    q.instrument, json.dumps(q.answers or {}, ensure_ascii=False), q.score,
                    q.submitted_at.isoformat() if q.submitted_at else None])
    snapshots = (await db.scalars(select(ModelSnapshot).order_by(ModelSnapshot.experiment_id, ModelSnapshot.arm))).all()
    if experiment_id:
        snapshots = [s for s in snapshots if s.experiment_id == experiment_id]
    provenance = wb.create_sheet("Model Provenance")
    provenance.append(["experiment_id", "arm", "provider", "model_id", "repository", "revision",
                       "engine_version", "provenance_status", "weights_immutable", "config_sha256", "frozen_at"])
    for snap in snapshots:
        provenance.append([snap.experiment_id, snap.arm, snap.provider, snap.model_id, snap.repository,
                           snap.revision, snap.engine_version, (snap.config or {}).get("provenance_status"),
                           (snap.config or {}).get("weights_immutable"), snap.config_sha256,
                           snap.frozen_at.isoformat() if snap.frozen_at else None])
    manifest = wb.create_sheet("Export Manifest")
    manifest.append(["field", "value"])
    manifest.append(["exported_at_utc", utcnow().isoformat()])
    manifest.append(["experiment_id_filter", experiment_id or "ALL"])
    manifest.append(["task_id_filter", task_id or "ALL"])
    manifest.append(["trace_rows", len(traces)])
    manifest.append(["request_rows", len(requests)])
    manifest.append(["event_rows", len(events)])
    manifest.append(["questionnaire_rows", len(questionnaires)])
    manifest.append(["privacy", "Participant codes are pseudonymous; workbook includes prompt and AI response text. Restrict access and follow consent/data-retention rules."])
    for sheet in wb.worksheets:
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        for cell in sheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="26364A")
        for column in sheet.columns:
            letter = column[0].column_letter
            width = min(42, max(12, max(len(str(c.value or "")) for c in column[:200]) + 2))
            sheet.column_dimensions[letter].width = width
    output = BytesIO()
    wb.save(output)
    suffix = f"-{experiment_id}" if experiment_id else ""
    return Response(output.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="llm-qoe-research{suffix}.xlsx"'})


@app.get("/api/scorer/queue")
async def scorer_queue(db: AsyncSession=Depends(get_db), user: User=Depends(current_user)):
    if user.role not in {"admin","scorer"}: raise HTTPException(403,"Scorer role required")
    scored=(await db.scalars(select(RubricScore.trace_id).where(RubricScore.scorer_id==user.id))).all()
    rows=(await db.execute(select(Trace,Task,ChatRequest).join(Task,Task.id==Trace.task_id)
        .join(ChatRequest,ChatRequest.trace_id==Trace.id).where(ChatRequest.status=="completed")
        .order_by(Trace.started_at,ChatRequest.started_at))).all()
    latest={}
    for trace,task,req in rows:
        latest[trace.id]=(trace,task,req)
    return [{"trace_id":trace.id,"task_code":task.task_code,"task_title":task.title,
        "task_prompt":task.prompt,"rubric":task.rubric,"response_text":req.response_text,"request_id":req.id}
        for trace,task,req in latest.values() if trace.id not in set(scored)]

@app.get("/api/admin/export/events.jsonl")
async def export_events(db: AsyncSession=Depends(get_db), admin: User=Depends(admin_user)):
    rows=(await db.scalars(select(Event).order_by(Event.occurred_at))).all()
    people=(await db.scalars(select(User))).all()
    code_map={u.id:(u.participant_code or "STAFF") for u in people}
    content="".join(json.dumps({"event_id":e.id,"trace_id":e.trace_id,"request_id":e.request_id,
      "participant_id":code_map.get(e.participant_id,"UNKNOWN"),"event_type":e.event_type,"occurred_at":e.occurred_at.isoformat(),
      "client_monotonic_ms":e.client_monotonic_ms,"payload":e.payload},ensure_ascii=False)+"\n" for e in rows)
    from fastapi.responses import Response
    return Response(content,media_type="application/x-ndjson",headers={"Content-Disposition":"attachment; filename=llm-qoe-events.jsonl"})

@app.get("/api/admin/export/study.json")
async def export_study(db: AsyncSession=Depends(get_db), admin: User=Depends(admin_user)):
    traces=(await db.scalars(select(Trace).order_by(Trace.started_at))).all()
    qdisc_events=(await db.scalars(select(Event).where(Event.event_type=="network_qdisc_measurement"))).all()
    qdisc_by_request={e.request_id:(e.payload or {}) for e in qdisc_events if e.request_id}
    result=[]
    for trace in traces:
        task=await db.get(Task,trace.task_id)
        assignment=await db.get(Assignment,trace.assignment_id)
        experiment=await db.get(Experiment,trace.experiment_id)
        participant=await db.get(User,trace.participant_id)
        snapshot=await db.scalar(select(ModelSnapshot).where(
            ModelSnapshot.experiment_id==trace.experiment_id,ModelSnapshot.arm==trace.model_arm))
        requests=(await db.scalars(select(ChatRequest).where(ChatRequest.trace_id==trace.id))).all()
        questionnaires=(await db.scalars(select(Questionnaire).where(Questionnaire.trace_id==trace.id))).all()
        scores=(await db.scalars(select(RubricScore).where(RubricScore.trace_id==trace.id))).all()
        study_session=await db.scalar(select(StudyTaskSession).where(StudyTaskSession.trace_id==trace.id))
        result.append({"trace":{"id":trace.id,"experiment_id":trace.experiment_id,"task_id":trace.task_id,
            "assignment_id":trace.assignment_id,"participant_id":participant.participant_code if participant else "UNKNOWN",
            "consent_version":participant.consent_version if participant else None,
            "consent_withdrawn_at":participant.consent_withdrawn_at.isoformat() if participant and participant.consent_withdrawn_at else None,
            "model_arm":trace.model_arm,
            "started_at":trace.started_at.isoformat()},
            "experiment":{"name":experiment.name,"protocol_version":experiment.protocol_version,"seed":experiment.seed},
            "task":{"task_code":task.task_code,"title":task.title,"rubric":task.rubric,
                "asset_filename":task.asset_filename,"asset_sha256":task.asset_sha256},
            "study_task_session":{"id":study_session.id,"task_version":study_session.task_version,
                "task_source_sha256":study_session.task_source_sha256,"active_stage":study_session.active_stage,
                "status":study_session.status,"final_reflection_requested":study_session.final_reflection_requested,
                "transcript":study_session.transcript,"started_at":study_session.started_at.isoformat() if study_session.started_at else None,
                "completed_at":study_session.completed_at.isoformat() if study_session.completed_at else None} if study_session else None,
            "assignment":{"sequence_no":assignment.sequence_no,"condition":assignment.condition},
            "model_snapshot":{"arm":snapshot.arm,"provider":snapshot.provider,"model_id":snapshot.model_id,
                "repository":snapshot.repository,"revision":snapshot.revision,"engine_version":snapshot.engine_version,
                "config":snapshot.config,"config_sha256":snapshot.config_sha256,
                "frozen_at":snapshot.frozen_at.isoformat() if snapshot.frozen_at else None} if snapshot else None,
            "requests":[{"id":r.id,"model":r.provider_model,"status":r.status,"prompt":r.prompt,
                "response_text":r.response_text,"ttft_ms":r.ttft_ms,"itl_mean_ms":r.itl_mean_ms,
                "tpot_ms":r.tpot_ms,"queue_time_ms":r.queue_time_ms,"e2e_latency_ms":r.e2e_latency_ms,
                "output_tokens":r.output_tokens,"chunk_count":r.chunk_count,"response_bytes":r.response_bytes,
                "response_chars":r.response_chars,"finish_reason":r.finish_reason,
                "qdisc_measurement":qdisc_by_request.get(r.id)} for r in requests],
            "questionnaires":[{"instrument":q.instrument,"answers":q.answers,"score":q.score} for q in questionnaires],
            "rubric_scores":[{"criterion_scores":r.criterion_scores,"total_score":r.total_score,
                "scorer_id":(await db.get(User,r.scorer_id)).participant_code if await db.get(User,r.scorer_id) else "UNKNOWN"} for r in scores]})
    return JSONResponse(result,headers={"Content-Disposition":"attachment; filename=llm-qoe-study-export.json"})

@app.get("/api/admin/export/requests.csv")
async def export_requests(db: AsyncSession=Depends(get_db), admin: User=Depends(admin_user)):
    rows=(await db.scalars(select(ChatRequest).order_by(ChatRequest.started_at))).all()
    people=(await db.scalars(select(User))).all()
    code_map={u.id:(u.participant_code or "STAFF") for u in people}
    import csv,io
    buf=io.StringIO(); writer=csv.writer(buf)
    qdisc_events = (await db.scalars(select(Event).where(Event.event_type == "network_qdisc_measurement"))).all()
    qdisc_by_request = {e.request_id: (e.payload or {}) for e in qdisc_events if e.request_id}
    writer.writerow(["request_id","trace_id","participant_id","model","status","participant_prompt_chars","ai_response_chars","ttft_ms","itl_mean_ms","tpot_ms","queue_time_ms","e2e_latency_ms","output_tokens","chunk_count","response_bytes","finish_reason","wan_qdisc_deltas_json","ifb_qdisc_deltas_json","qdisc_measurement_window","started_at","completed_at"])
    for r in rows:
        q = qdisc_by_request.get(r.id, {})
        writer.writerow([r.id,r.trace_id,code_map.get(r.participant_id,"UNKNOWN"),r.provider_model,r.status,len(r.prompt or ""),r.response_chars,r.ttft_ms,r.itl_mean_ms,r.tpot_ms,r.queue_time_ms,r.e2e_latency_ms,r.output_tokens,r.chunk_count,r.response_bytes,r.finish_reason,json.dumps(q.get("wan_qdisc_deltas"),ensure_ascii=False),json.dumps(q.get("ifb_qdisc_deltas"),ensure_ascii=False),q.get("measurement_window"),r.started_at,r.completed_at])
    from fastapi.responses import Response
    return Response(buf.getvalue(),media_type="text/csv",headers={"Content-Disposition":"attachment; filename=llm-qoe-requests.csv"})
