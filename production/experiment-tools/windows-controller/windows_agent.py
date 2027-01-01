import hmac, json, os, re, subprocess, threading, time, shutil, urllib.request, uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

BASE = Path(__file__).resolve().parent
PROFILES = BASE / "profiles"
CONSIM = Path(os.environ.get("CONSIM_EXE", r"C:\Program Files\SoftPerfect Connection Emulator\consim.exe"))
TOKEN = os.environ.get("QOE_WINDOWS_AGENT_TOKEN", "")
HOST = os.environ.get("QOE_WINDOWS_AGENT_HOST", "0.0.0.0")
PORT = int(os.environ.get("QOE_WINDOWS_AGENT_PORT", "8091"))
ADAPTER_INDEX = 3
EXPECTED_MAC = "f0:4e:a4:2b:ff:9d"
DESTINATION = "192.168.50.1"
TRIAL_SECONDS = 55
LOCK = threading.RLock()
LAST_PROFILE = None
LAST_OPERATION = None
STARTED_AT = None
MANAGER_LOCK = threading.RLock()
MANAGER = {
    "active": False, "session_id": None, "started_at_epoch": None,
    "deadline_epoch": None, "deadline_monotonic": None,
    "backend_deadline_epoch": None,
    "outcome": "idle", "stop_reason": None,
    "restart_count": 0, "last_error": None, "stopped_at_epoch": None,
    "iperf3_initial": "not_started", "iperf3_initial_batches": [],
    "iperf3_final": "not_started", "iperf3_profile_batches": [],
    "completion_detected_before_deadline": False,
    "completion_remaining_seconds": None,
    "completion_detected_epoch": None,
    "completion_backend_epoch": None,
    "completed_assignments": 0,
    "total_assignments": 0,
}
IPERF3_LOCK = threading.Lock()
ALLOWED_PARTICIPANT_IP = "192.168.50.1"


# Append-only, per-session SoftPerfect profile timeline. Wall-clock timestamps are
# recorded in UTC; iPerf3 tests are attributed only when their full interval is
# inside a confirmed profile interval.
PROFILE_TIMELINE = []
PROFILE_TIMELINE_LOCK = threading.RLock()

def _utc_iso():
    return datetime.now(timezone.utc).isoformat()

def begin_profile_transition(profile_name, source, request_context=None):
    event = {
        "transition_id": str(uuid.uuid4()),
        "profile_name": profile_name,
        "source": source,
        "transition_started_monotonic_ns": time.monotonic_ns(),
        "transition_started_at_utc": _utc_iso(),
        "profile_verified_at_utc": None,
        "profile_verified_monotonic_ns": None,
        "transition_status": "pending",
        "session_id": MANAGER.get("session_id"),
        "request_id": (request_context or {}).get("request_id"),
        "request_started_at_utc": (request_context or {}).get("request_started_at_utc"),
    }
    with PROFILE_TIMELINE_LOCK:
        PROFILE_TIMELINE.append(event)
        if len(PROFILE_TIMELINE) > 2000:
            del PROFILE_TIMELINE[:-2000]
    return event

def verify_profile_transition(event):
    with PROFILE_TIMELINE_LOCK:
        event["profile_verified_monotonic_ns"] = time.monotonic_ns()
        event["profile_verified_at_utc"] = _utc_iso()
        event["transition_status"] = "verified"
        return event["profile_verified_at_utc"]

def fail_profile_transition(event, error):
    with PROFILE_TIMELINE_LOCK:
        event["transition_status"] = "failed"
        event["transition_failed_at_utc"] = _utc_iso()
        event["error"] = str(error)[:500]

def _parse_utc_iso(value):
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)

def classify_iperf3_test(started_at_utc, finished_at_utc,
                         started_monotonic_ns=None, finished_monotonic_ns=None,
                         session_id=None):
    try:
        test_start_utc = _parse_utc_iso(started_at_utc)
        test_end_utc = _parse_utc_iso(finished_at_utc)
        if test_end_utc < test_start_utc:
            raise ValueError("test end precedes start")
    except Exception as exc:
        return {"attribution_status": "unknown", "attributed_profile": None,
                "profile_at_test_start": None, "profile_at_test_end": None,
                "attribution_reason": "invalid_test_interval: " + str(exc)[:160]}
    with PROFILE_TIMELINE_LOCK:
        timeline = [dict(item) for item in PROFILE_TIMELINE
                    if session_id is None or item.get("session_id") == session_id]

    use_monotonic = (
        started_monotonic_ns is not None and finished_monotonic_ns is not None and
        all(item.get("transition_started_monotonic_ns") is not None for item in timeline)
    )
    if use_monotonic:
        test_start = int(started_monotonic_ns)
        test_end = int(finished_monotonic_ns)
        if test_end < test_start:
            return {"attribution_status": "unknown", "attributed_profile": None,
                    "profile_at_test_start": None, "profile_at_test_end": None,
                    "attribution_reason": "monotonic test end precedes start"}
        get_start = lambda item: int(item["transition_started_monotonic_ns"])
        get_verified = lambda item: (int(item["profile_verified_monotonic_ns"])
                                     if item.get("profile_verified_monotonic_ns") is not None else None)
    else:
        test_start, test_end = test_start_utc, test_end_utc
        get_start = lambda item: _parse_utc_iso(item["transition_started_at_utc"])
        get_verified = lambda item: (_parse_utc_iso(item["profile_verified_at_utc"])
                                     if item.get("profile_verified_at_utc") else None)
    timeline.sort(key=get_start)

    def confirmed_profile_at(instant):
        candidates = []
        for event in timeline:
            if event.get("transition_status") != "verified":
                continue
            try:
                verified_at = get_verified(event)
            except Exception:
                continue
            if verified_at is not None and verified_at <= instant:
                candidates.append((verified_at, event))
        if not candidates:
            return None
        return max(candidates, key=lambda pair: pair[0])[1]

    at_start = confirmed_profile_at(test_start)
    at_end = confirmed_profile_at(test_end)
    start_profile = at_start.get("profile_name") if at_start else None
    end_profile = at_end.get("profile_name") if at_end else None

    # The actual SoftPerfect transition is bounded by command start and
    # successful status verification. Any overlap is left unassigned.
    for event in timeline:
        try:
            transition_start = get_start(event)
            transition_end = get_verified(event)
        except Exception:
            continue
        if test_end >= transition_start and (transition_end is None or test_start < transition_end):
            return {"attribution_status": "transition_overlap", "attributed_profile": None,
                    "profile_at_test_start": start_profile, "profile_at_test_end": end_profile,
                    "transition_id": event.get("transition_id"),
                    "transition_profile": event.get("profile_name"),
                    "transition_started_at_utc": event.get("transition_started_at_utc"),
                    "profile_verified_at_utc": event.get("profile_verified_at_utc"),
                    "attribution_clock_basis": "monotonic_ns" if use_monotonic else "utc_wall_clock",
                    "attribution_reason": "test interval overlaps a profile transition window"}

    if at_start is None or at_end is None:
        return {"attribution_status": "unknown", "attributed_profile": None,
                "profile_at_test_start": start_profile, "profile_at_test_end": end_profile,
                "attribution_clock_basis": "monotonic_ns" if use_monotonic else "utc_wall_clock",
                "attribution_reason": "no confirmed profile at one or both test boundaries"}
    if start_profile != end_profile:
        return {"attribution_status": "transition_overlap", "attributed_profile": None,
                "profile_at_test_start": start_profile, "profile_at_test_end": end_profile,
                "attribution_clock_basis": "monotonic_ns" if use_monotonic else "utc_wall_clock",
                "attribution_reason": "confirmed profile differs across test interval"}
    return {"attribution_status": "valid", "attributed_profile": start_profile,
            "profile_at_test_start": start_profile, "profile_at_test_end": end_profile,
            "profile_transition_id": at_end.get("transition_id"),
            "profile_verified_at_utc": at_end.get("profile_verified_at_utc"),
            "attribution_clock_basis": "monotonic_ns" if use_monotonic else "utc_wall_clock",
            "attribution_reason": "entire test interval is within a confirmed profile interval"}


def cli(*args, timeout=15):
    p = subprocess.run([str(CONSIM), *map(str,args)], capture_output=True, text=True,
        timeout=timeout, creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
    out = (p.stdout or "").strip()
    try: data = json.loads(out) if out else None
    except json.JSONDecodeError: data = None
    return p.returncode, out, (p.stderr or "").strip(), data

def check_adapter():
    rc, out, err, _ = cli("adapters")
    if rc:
        raise RuntimeError("Could not read SoftPerfect adapters: " + (err or out))

    expected = EXPECTED_MAC.lower().replace("-", ":")
    matches = []

    for line in out.splitlines():
        m = re.match(
            r"^\s*(\d+)\s+(.+?)\s+mtu\s+\d+\s+([0-9a-fA-F:.-]+)(?:\s|$)",
            line,
            re.IGNORECASE
        )
        if not m:
            continue

        index = int(m.group(1))
        name = m.group(2).strip()
        mac = m.group(3).lower().replace("-", ":")

        if mac == expected and "ethernet" in name.lower():
            matches.append({"name": name, "index": index, "mac": mac})

    if len(matches) != 1:
        raise RuntimeError(
            "Expected exactly one physical Ethernet adapter with MAC "
            + EXPECTED_MAC + "; found " + str(len(matches))
        )

    adapter = matches[0]

    if adapter["index"] != ADAPTER_INDEX:
        raise RuntimeError(
            "Physical Ethernet adapter index mismatch: expected "
            + str(ADAPTER_INDEX) + ", found " + str(adapter["index"])
        )

    return adapter

def status():
    rc, out, err, data = cli("status","--json")
    if rc or not isinstance(data,dict): raise RuntimeError("consim status --json failed")
    return data

def active(s):
    return str(s.get("state","")).lower() not in ("","idle","stopped")


def verify_runtime_adapter(s, adapter):
    adapters = s.get("adapters")

    if not isinstance(adapters, list):
        raise RuntimeError("Runtime adapter information missing from SoftPerfect status")

    active_adapters = [
        a for a in adapters
        if isinstance(a, dict) and a.get("active") is True
    ]

    expected_mac = EXPECTED_MAC.lower().replace("-", ":")

    matches = [
        a for a in active_adapters
        if int(a.get("index", -1)) == adapter["index"]
        and str(a.get("mac", "")).lower().replace("-", ":") == expected_mac
    ]

    if len(active_adapters) != 1 or len(matches) != 1:
        raise RuntimeError(
            "Wrong runtime adapter. Expected physical Ethernet "
            + EXPECTED_MAC + "; actual active adapters: "
            + json.dumps(active_adapters)
        )

VALUES = {
    "response-profile-1": (30, 8, 0.2, 10.0),
    "response-profile-2": (100, 25, 0.8, 5.0),
    "response-profile-3": (220, 55, 1.8, 2.0),
    "response-profile-4": (380, 95, 3.5, 1.0),
    "response-profile-5": (550, 140, 5.0, 0.5),
}
def choose(payload):
    vals = tuple(float(payload.get(k,0)) for k in
                 ("latency_ms","jitter_ms","loss_pct","bandwidth_mbps"))
    for name, expected in VALUES.items():
        if all(abs(a-b)<1e-5 for a,b in zip(vals,expected)): return name
    if all(abs(v)<1e-5 for v in vals): return "baseline"
    raise ValueError("Only the five configured profiles or zero-valued baseline are allowed")

def apply(name, request_context=None):
    global LAST_PROFILE, LAST_OPERATION, STARTED_AT
    if name not in VALUES: raise ValueError("Profile not allowlisted")
    path = PROFILES / (name + ".json")
    if not path.is_file(): raise RuntimeError("Allowlisted profile file missing")
    with MANAGER_LOCK:
        if not MANAGER["active"]:
            raise RuntimeError("No active participant experiment session; shaping is not permitted")
        with LOCK:
            adapter = check_adapter()
            before = status()
            if active(before):
                verify_runtime_adapter(before, adapter)
                op = "apply"
            else:
                op = "start"
            transition = begin_profile_transition(name, "participant_profile_request", request_context)
            try:
                if op == "apply":
                    rc,out,err,_ = cli("apply",str(path),"--json")
                else:
                    rc,out,err,_ = cli("start",str(path),"--adapter",str(adapter["index"]),
                                       "--seconds",str(TRIAL_SECONDS),"--json")
                if rc: raise RuntimeError("consim " + op + " failed: " + (err or out))
                after = status()
                verify_runtime_adapter(after, adapter)
                prof = after.get("profile") if isinstance(after.get("profile"),dict) else {}
                verified = active(after) and int(prof.get("rule_count",0)) == 1
                if not verified: raise RuntimeError("Engine did not confirm an active run with exactly one rule")
            except Exception as exc:
                fail_profile_transition(transition, exc)
                raise
            LAST_PROFILE, LAST_OPERATION = name, op
            if op == "start": STARTED_AT = time.time()
            applied_at = verify_profile_transition(transition)
            profile_context = {"profile_name": name, "latency_ms": VALUES[name][0], "jitter_ms": VALUES[name][1],
                "loss_pct": VALUES[name][2], "bandwidth_mbps": VALUES[name][3],
                "profile_transition_id": transition["transition_id"],
                "profile_transition_started_at_utc": transition["transition_started_at_utc"],
                "profile_applied_at_utc": applied_at,
                "session_id": MANAGER.get("session_id"), "request_id": (request_context or {}).get("request_id"),
                "request_started_at_utc": (request_context or {}).get("request_started_at_utc"),
                "profile_verification": "softperfect_status_active_rule_count_1"}
            # Complete two full batches while this verified profile remains active.
            measurement_repetitions = []
            for repeat_index in range(1, 3):
                repeat_context = {**profile_context, "measurement_repeat_index": repeat_index,
                                  "measurement_repeat_total": 2}
                measurement_repetitions.append(run_iperf3_batch("profile_applied", repeat_context))
            measurement_complete = (
                len(measurement_repetitions) == 2
                and all(bool(item.get("available")) and bool(item.get("relay_accepted"))
                        for item in measurement_repetitions)
            )
            return {"applied":True,"profile_name":name,"profile_transition_id":transition["transition_id"],
              "profile_transition_started_at_utc":transition["transition_started_at_utc"],
              "profile_applied_at_utc":applied_at,
              "iperf3_triggered":True,"iperf3_execution":"synchronous_stable_profile_window",
              "iperf3_repeat_count":len(measurement_repetitions),
              "iperf3_measurement_complete":measurement_complete,
              "iperf3_repetitions":measurement_repetitions,
              "iperf3_trigger":"after_softperfect_verified_apply","controller":"softperfect-windows-ndis",
              "operation":op,"adapter":adapter,"destination":DESTINATION,"direction":"outbound",
              "profile_verification":{"verified":True,"verification_source":"consim status --json",
                 "engine_active":True,"rule_count":1},
              "trial":{"state":"trial","session_limit_seconds":60,"requested_seconds":TRIAL_SECONDS},
              "status":after}


def reset(request_context=None, record_transition=False):
    global LAST_PROFILE, LAST_OPERATION, STARTED_AT
    with LOCK:
        transition = begin_profile_transition("baseline", "participant_baseline_request", request_context) if record_transition else None
        try:
            s = status()
            if active(s):
                rc,out,err,_ = cli("stop","--json")
                if rc: raise RuntimeError("consim stop failed: " + (err or out))
            after = status()
            if active(after): raise RuntimeError("Engine did not confirm idle after stop")
        except Exception as exc:
            if transition is not None:
                fail_profile_transition(transition, exc)
            raise
        LAST_PROFILE, LAST_OPERATION, STARTED_AT = None, "stop", None
        response = {"applied":True,"profile_name":"baseline",
          "profile_verification":{"verified":True,"verification_source":"consim status --json","engine_idle":True},
          "status":after}
        if transition is not None:
            applied_at = verify_profile_transition(transition)
            profile_context = {"profile_name":"baseline", "latency_ms":0, "jitter_ms":0,
                "loss_pct":0, "bandwidth_mbps":0,
                "profile_transition_id":transition["transition_id"],
                "profile_transition_started_at_utc":transition["transition_started_at_utc"],
                "profile_applied_at_utc":applied_at, "session_id":MANAGER.get("session_id"),
                "request_id":(request_context or {}).get("request_id"),
                "request_started_at_utc":(request_context or {}).get("request_started_at_utc"),
                "profile_verification":"softperfect_status_engine_idle_baseline"}
            threading.Thread(target=run_iperf3_batch, args=("profile_applied", profile_context),
                name="qoe-iperf3-baseline-transition", daemon=True).start()
            response.update({"profile_transition_id":transition["transition_id"],
                "profile_transition_started_at_utc":transition["transition_started_at_utc"],
                "profile_applied_at_utc":applied_at,"iperf3_triggered":True})
        return response



def udp_target_for_profile(profile_context):
    """Use a fixed offered UDP load below the smallest configured profile cap."""
    return 0.25


def run_iperf3_batch(phase, profile_context=None):
    """Run timestamped physical-Ethernet iPerf3 tests and relay raw results."""
    profile_context = dict(profile_context or {})
    is_profile = phase == "profile_applied"
    state_key = "iperf3_initial" if phase == "session_start" else "iperf3_final"
    if not IPERF3_LOCK.acquire(timeout=60):
        outcome = {"available": False, "relay_accepted": False, "reason": "iperf3_batch_lock_timeout",
                   "phase": phase, "profile": profile_context}
        with MANAGER_LOCK:
            if is_profile: MANAGER.setdefault("iperf3_profile_batches", []).append(outcome)
            else: MANAGER[state_key] = outcome
        return outcome
    try:
        with MANAGER_LOCK:
            if not is_profile and phase != "session_start" and MANAGER.get(state_key) not in ("running", "not_started"):
                return MANAGER.get(state_key)
        executable = shutil.which("iperf3.exe") or shutil.which("iperf3")
        with MANAGER_LOCK:
            batch_session_id = MANAGER.get("session_id")
        batch_id = str(uuid.uuid4())
        batch_started = _utc_iso()
        results = {}
        # Offer UDP at twice the configured cap (bounded to 1–20 Mbps).
        # Baseline has no configured cap, so use 20 Mbps as the reference load.
        udp_target_mbps = udp_target_for_profile(profile_context)
        test_specs = [
            ("tcp_upload", [], 3),
            ("tcp_download", ["-R"], 3),
            ("udp", ["-u", "-b", f"{udp_target_mbps:g}M", "-l", "256"], 10),
        ]
        for name, extra, duration_seconds in test_specs:
            if not executable:
                results[name] = {"available": False, "reason": "iperf3_not_found_on_hp_path",
                                 "execution_status": "not_run"}
                continue
            test_started = _utc_iso()
            test_started_monotonic_ns = time.monotonic_ns()
            cmd = [executable, "-c", DESTINATION, "-B", "192.168.50.2", "-p", "5201",
                   "-t", str(duration_seconds), "-J", *extra]
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=duration_seconds + 12,
                                      creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                raw = (proc.stdout or "").strip()
                try: parsed = json.loads(raw) if raw else None
                except json.JSONDecodeError: parsed = None
                test_finished = _utc_iso()
                test_finished_monotonic_ns = time.monotonic_ns()
                attribution = classify_iperf3_test(test_started, test_finished,
                                                   test_started_monotonic_ns, test_finished_monotonic_ns,
                                                   batch_session_id)
                results[name] = {"available": proc.returncode == 0 and isinstance(parsed, dict),
                                 "execution_status": "completed" if proc.returncode == 0 else "failed",
                                 "exit_code": proc.returncode, "started_at_utc": test_started,
                                 "finished_at_utc": test_finished,
                                 "started_monotonic_ns": test_started_monotonic_ns,
                                 "finished_monotonic_ns": test_finished_monotonic_ns, **attribution,
                                 "result": parsed, "stderr": (proc.stderr or "").strip()[:1200]}
            except Exception as exc:
                test_finished = _utc_iso()
                test_finished_monotonic_ns = time.monotonic_ns()
                attribution = classify_iperf3_test(test_started, test_finished,
                                                   test_started_monotonic_ns, test_finished_monotonic_ns,
                                                   batch_session_id)
                results[name] = {"available": False, "execution_status": "failed",
                                 "started_at_utc": test_started, "finished_at_utc": test_finished,
                                 "started_monotonic_ns": test_started_monotonic_ns,
                                 "finished_monotonic_ns": test_finished_monotonic_ns,
                                 **attribution, "reason": str(exc)[:500]}
        batch_finished = _utc_iso()
        payload = {"schema_version": 1, "source": "hp_windows_iperf3_client", "batch_id": batch_id,
                   "client": {"bind_ip": "192.168.50.2"}, "server": {"bind_ip": DESTINATION, "port": 5201},
                   "profile_application": profile_context,
                   "udp_target_mbps": udp_target_mbps,
                   "udp_datagram_size_bytes": 256,
                   "measurement": {"session_id": batch_session_id, "phase": phase, "batch_started_at_utc": batch_started,
                                   "measured_at_utc": batch_started,
                                   "batch_timestamp_semantics": "batch_started_at_utc_only; use each test started_at_utc and finished_at_utc for measurement timing",
                                   "batch_finished_at_utc": batch_finished,
                                   "measurement_direction": "HP_egress_to_ASUS_ingress",
                                   "physical_interface_mac": EXPECTED_MAC, "tests": results}}
        outcome = {"available": False, "relay_accepted": False, "phase": phase, "batch_id": batch_id,
                   "udp_target_mbps": udp_target_mbps,
                   "udp_datagram_size_bytes": 256,
                   "profile": profile_context, "batch_started_at_utc": batch_started,
                   "batch_finished_at_utc": batch_finished,
                   "tests": {k: v.get("available", False) for k, v in results.items()},
                   "test_attribution": {k: {"status": v.get("attribution_status"),
                                           "profile": v.get("attributed_profile")}
                                       for k, v in results.items()}}
        try:
            req = urllib.request.Request("http://192.168.50.1:5202/iperf3",
                data=json.dumps(payload, separators=(",", ":")).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=12) as response:
                outcome["relay_status"] = int(response.status)
                outcome["relay_accepted"] = int(response.status) == 202
            outcome["available"] = bool(executable) and all(v.get("available", False) for v in results.values()) and outcome["relay_accepted"]
            if not outcome["relay_accepted"]:
                outcome["reason"] = "asus_relay_did_not_confirm_queue_acceptance"
        except Exception as exc:
            outcome["reason"] = "asus_relay_delivery_failed"
            outcome["detail"] = str(exc)[:500]
        with MANAGER_LOCK:
            if is_profile:
                MANAGER.setdefault("iperf3_profile_batches", []).append(outcome)
                MANAGER["iperf3_profile_batches"] = MANAGER["iperf3_profile_batches"][-100:]
            elif phase == "session_start":
                batches = MANAGER.setdefault("iperf3_initial_batches", [])
                batches.append(outcome)
                MANAGER["iperf3_initial"] = {
                    "available": all(bool(item.get("available")) for item in batches),
                    "phase": "session_start",
                    "repeat_count": len(batches),
                    "repetitions": list(batches),
                }
            else:
                MANAGER[state_key] = outcome
        return outcome
    finally:
        IPERF3_LOCK.release()


def run_iperf3_batch_with_profile_lock(phase):
    """Serialize final/early batches with profile apply and verified baseline reset."""
    with LOCK:
        return run_iperf3_batch(phase)


def _parse_epoch(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("A valid UTC timestamp is required")
    parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def manager_snapshot():
    with MANAGER_LOCK:
        snapshot = dict(MANAGER)
    with PROFILE_TIMELINE_LOCK:
        current_session_id = snapshot.get("session_id")
        snapshot["profile_timeline"] = [dict(item) for item in PROFILE_TIMELINE
                                        if item.get("session_id") == current_session_id]
    return snapshot


def _stop_manager_engine():
    result = reset()
    if not result.get("profile_verification", {}).get("engine_idle"):
        raise RuntimeError("SoftPerfect did not confirm idle after experiment stop")
    return result


def start_experiment_session(payload):
    started = _parse_epoch(payload.get("started_at"))
    backend_deadline = _parse_epoch(payload.get("expires_at"))
    session_id = str(payload.get("session_id") or "").strip()
    now_wall = time.time()
    now_mono = time.monotonic()
    remaining = float(payload.get("remaining_seconds_exact", backend_deadline - now_wall))
    if not session_id or len(session_id) > 128:
        raise ValueError("A valid session_id is required")
    if remaining <= 0 or remaining > 600.5:
        raise ValueError("The participant experiment session has expired or exceeds 10 minutes")
    duration = backend_deadline - started
    if duration <= 0 or duration > 600.5:
        raise ValueError("Experiment session duration must not exceed 600 seconds")
    deadline_epoch = now_wall + remaining
    deadline_monotonic = now_mono + remaining
    with MANAGER_LOCK:
        if MANAGER["active"]:
            if MANAGER["session_id"] == session_id:
                return {"accepted": True, "already_active": True, "manager": manager_snapshot()}
            previous_deadline = float(MANAGER.get("deadline_monotonic") or 0)
            if time.monotonic() < previous_deadline:
                raise RuntimeError("Another participant experiment session is already managed")
        _stop_manager_engine()
        with PROFILE_TIMELINE_LOCK:
            baseline_mono = time.monotonic_ns()
            baseline_at = _utc_iso()
            PROFILE_TIMELINE.append({
                "transition_id": str(uuid.uuid4()), "profile_name": "baseline",
                "source": "experiment_session_start_baseline",
                "transition_started_at_utc": baseline_at,
                "transition_started_monotonic_ns": baseline_mono,
                "profile_verified_at_utc": baseline_at,
                "profile_verified_monotonic_ns": baseline_mono,
                "transition_status": "verified", "session_id": session_id,
            })
        MANAGER.update({
            "active": True, "session_id": session_id,
            "started_at_epoch": started, "deadline_epoch": deadline_epoch,
            "deadline_monotonic": deadline_monotonic,
            "backend_deadline_epoch": backend_deadline,
            "outcome": "running", "stop_reason": None,
            "restart_count": 0, "last_error": None, "stopped_at_epoch": None,
            "iperf3_initial": "running", "iperf3_initial_batches": [],
            "iperf3_final": "not_started", "iperf3_profile_batches": [],
            "completion_detected_before_deadline": False,
            "completion_remaining_seconds": None,
            "completion_detected_epoch": None,
            "completion_backend_epoch": None,
            "completed_assignments": 0,
            "total_assignments": 0,
        })
    baseline_context = {"profile_name": "baseline", "latency_ms": 0, "jitter_ms": 0,
        "loss_pct": 0, "bandwidth_mbps": 0, "profile_applied_at_utc": baseline_at,
        "profile_verification": "softperfect_status_engine_idle_baseline",
        "session_id": session_id}
    # Complete repeated baseline measurements before allowing a profile change.
    baseline_outcomes = []
    for repeat_index in range(1, 3):
        repeat_context = {**baseline_context, "measurement_repeat_index": repeat_index,
                          "measurement_repeat_total": 2}
        baseline_outcomes.append(run_iperf3_batch("session_start", repeat_context))
    return {"accepted": True, "already_active": False,
            "baseline_measurements_complete": len(baseline_outcomes) == 2,
            "baseline_measurement_repetitions": baseline_outcomes,
            "manager": manager_snapshot()}


def stop_experiment_session(payload):
    session_id = str(payload.get("session_id") or "").strip()
    requested = str(payload.get("outcome") or "agent_stopped").strip().lower()
    allowed = {
        "completed", "token_expired", "time_expired",
        "session_invalidated", "agent_stopped", "manual_stop",
    }
    if requested not in allowed:
        raise ValueError("Unsupported experiment stop outcome")
    with MANAGER_LOCK:
        if MANAGER["session_id"] and session_id != MANAGER["session_id"]:
            raise ValueError("Session ID does not match the active controller session")
        if not MANAGER["active"]:
            current = status()
            if active(current):
                _stop_manager_engine()
                current = status()
            return {"accepted": True, "already_stopped": True,
                    "engine_idle": not active(current), "manager": manager_snapshot(),
                    "engine_status": current}
        deadline = float(MANAGER.get("deadline_monotonic") or 0)
        if requested == "completed" and not MANAGER.get("completion_detected_before_deadline"):
            raise ValueError("Task completion was not confirmed by the backend before the deadline")
        final_outcome = (
            "completed" if requested == "completed" and MANAGER.get("completion_detected_before_deadline")
            else ("time_expired" if time.monotonic() >= deadline else requested)
        )
        _stop_manager_engine()
        MANAGER.update({
            "active": False, "outcome": final_outcome,
            "stop_reason": requested, "stopped_at_epoch": time.time(),
            "last_error": None,
        })
        return {"accepted": True, "already_stopped": False,
                "engine_idle": True, "manager": manager_snapshot()}


def request_final_measurement(payload):
    session_id = str(payload.get("session_id") or "").strip()
    remaining = float(payload.get("remaining_seconds_exact", 0))
    completed_at = _parse_epoch(payload.get("all_assigned_tasks_completed_at"))
    total = int(payload.get("assignments_total", 0))
    completed = int(payload.get("assignments_completed", 0))
    if remaining <= 0 or remaining > 600.5:
        raise ValueError("Backend did not confirm task completion before the experiment deadline")
    if total <= 0 or completed != total:
        raise ValueError("Backend did not confirm that every assigned task is completed")
    with MANAGER_LOCK:
        if session_id != MANAGER.get("session_id"):
            raise ValueError("Session ID does not match the controller session")
        backend_start = float(MANAGER.get("started_at_epoch") or 0)
        backend_deadline = float(MANAGER.get("backend_deadline_epoch") or 0)
        if completed_at < backend_start or completed_at > backend_deadline:
            raise ValueError("Backend completion timestamp falls outside the participant session")
        # The backend's positive remaining_seconds_exact proves that all tasks
        # were completed before its deadline, even if this notification arrives
        # a few seconds later over the LAN.
        MANAGER["completion_detected_before_deadline"] = True
        MANAGER["completion_remaining_seconds"] = remaining
        MANAGER["completion_detected_epoch"] = time.time()
        MANAGER["completion_backend_epoch"] = completed_at
        MANAGER["completed_assignments"] = completed
        MANAGER["total_assignments"] = total

        if not MANAGER["active"]:
            current = status()
            if active(current):
                _stop_manager_engine()
            if MANAGER.get("outcome") == "time_expired":
                MANAGER.update({
                    "outcome": "completed",
                    "stop_reason": "all_tasks_completed_before_deadline",
                })
            if MANAGER.get("iperf3_final") == "not_started":
                MANAGER["iperf3_final"] = {
                    "available": False, "phase": "early_completion",
                    "reason": "deadline_passed_before_final_measurement",
                }
            return {"accepted": True, "completion_recorded": True,
                    "deadline_already_reached": True, "manager": manager_snapshot()}

        local_remaining = float(MANAGER.get("deadline_monotonic") or 0) - time.monotonic()
        current = MANAGER.get("iperf3_final")
        if current in ("not_started", "running"):
            if current == "not_started":
                if remaining <= 40 or local_remaining <= 40:
                    MANAGER["iperf3_final"] = {
                        "available": False, "phase": "early_completion",
                        "reason": "insufficient_time_before_deadline",
                    }
                    return {"accepted": True, "completion_recorded": True,
                            "final_measurement_skipped": True, "manager": manager_snapshot()}
                MANAGER["iperf3_final"] = "running"
                threading.Thread(target=run_iperf3_batch_with_profile_lock, args=("early_completion",),
                                 name="qoe-iperf3-early-final", daemon=True).start()
            return {"accepted": True, "completion_recorded": True,
                    "already_running": current == "running", "manager": manager_snapshot()}
        return {"accepted": True, "completion_recorded": True,
                "already_finished": True, "manager": manager_snapshot()}

def _start_last_profile_after_trial():
    global LAST_PROFILE, LAST_OPERATION, STARTED_AT
    if not LAST_PROFILE:
        return False
    path = PROFILES / (LAST_PROFILE + ".json")
    if not path.is_file():
        raise RuntimeError("Last selected profile file is missing")
    adapter = check_adapter()
    transition = begin_profile_transition(LAST_PROFILE, "automatic_softperfect_trial_restart")
    try:
        rc, out, err, _ = cli(
            "start", str(path), "--adapter", str(adapter["index"]),
            "--seconds", str(TRIAL_SECONDS), "--json"
        )
        if rc:
            raise RuntimeError("SoftPerfect trial restart failed: " + (err or out))
        after = status()
        verify_runtime_adapter(after, adapter)
        profile = after.get("profile") if isinstance(after.get("profile"), dict) else {}
        if not active(after) or int(profile.get("rule_count", 0)) != 1:
            raise RuntimeError("SoftPerfect did not confirm the restarted profile")
    except Exception as exc:
        fail_profile_transition(transition, exc)
        raise
    verify_profile_transition(transition)
    LAST_OPERATION = "automatic_trial_restart"
    STARTED_AT = time.time()
    return True


def session_supervisor():
    while True:
        time.sleep(1)
        with MANAGER_LOCK:
            if not MANAGER["active"]:
                continue
            now = time.time()
            deadline = float(MANAGER.get("deadline_monotonic") or 0)
            if time.monotonic() >= deadline - 60 and MANAGER.get("iperf3_final") == "not_started":
                MANAGER["iperf3_final"] = "running"
                threading.Thread(target=run_iperf3_batch_with_profile_lock, args=("near_deadline",),
                                 name="qoe-iperf3-final", daemon=True).start()
            if time.monotonic() >= deadline:
                try:
                    _stop_manager_engine()
                    completed_before_deadline = bool(MANAGER.get("completion_detected_before_deadline"))
                    MANAGER.update({
                        "active": False,
                        "outcome": "completed" if completed_before_deadline else "time_expired",
                        "stop_reason": "all_tasks_completed_before_deadline" if completed_before_deadline else "10_minute_deadline",
                        "stopped_at_epoch": now, "last_error": None,
                    })
                except Exception as exc:
                    MANAGER.update({
                        "active": False, "outcome": "controller_error",
                        "stop_reason": "deadline_stop_failed",
                        "stopped_at_epoch": now, "last_error": str(exc),
                    })
                continue
            try:
                current = status()
                if not LAST_PROFILE:
                    # A baseline/no-impairment phase is still a valid active experiment.
                    if active(current):
                        verify_runtime_adapter(current, check_adapter())
                    continue
                if active(current):
                    verify_runtime_adapter(current, check_adapter())
                    continue
                stopped_by = str(current.get("stopped_by", "")).lower()
                if stopped_by == "duration":
                    with LOCK:
                        _start_last_profile_after_trial()
                    MANAGER["restart_count"] = int(MANAGER["restart_count"]) + 1
                    continue
                MANAGER.update({
                    "active": False, "outcome": "engine_stopped_unexpectedly",
                    "stop_reason": stopped_by or "engine_idle",
                    "stopped_at_epoch": now,
                })
            except Exception as exc:
                try:
                    _stop_manager_engine()
                except Exception:
                    pass
                MANAGER.update({
                    "active": False, "outcome": "controller_error",
                    "stop_reason": "supervisor_error",
                    "stopped_at_epoch": now, "last_error": str(exc),
                })

class Handler(BaseHTTPRequestHandler):
    def send_json(self, code, obj):
        b=json.dumps(obj,separators=(",",":")).encode()
        self.send_response(code); self.send_header("Content-Type","application/json")
        self.send_header("Content-Length",str(len(b))); self.end_headers(); self.wfile.write(b)
    def authorized(self):
        return bool(TOKEN) and hmac.compare_digest(self.headers.get("Authorization",""),"Bearer "+TOKEN)
    def do_GET(self):
        path=urlparse(self.path).path
        if path=="/experiment/status":
            peer=str(self.client_address[0]).split("%",1)[0]
            if peer.startswith("::ffff:"): peer=peer[7:]
            if peer != ALLOWED_PARTICIPANT_IP and not (peer in ("127.0.0.1", "::1") and self.authorized()):
                return self.send_json(403,{"error":"direct-Ethernet participant peer only"})
            return self.send_json(200,manager_snapshot())
        if not self.authorized(): return self.send_json(401,{"error":"unauthorized"})
        if path=="/health": return self.send_json(200,{"ok":True,"controller":"softperfect-windows-ndis"})
        if path=="/status":
            try:
                s=status()
                return self.send_json(200,{"available":True,"controller":"softperfect-windows-ndis",
                    "state":s.get("state"),"driver":s.get("driver"),"driver_problem":s.get("driver_problem"),
                    "profile":s.get("profile",{}),"counters":s.get("counters",{}),
                    "adapter":check_adapter(),"last_profile_requested":LAST_PROFILE,
                    "last_operation":LAST_OPERATION,"run_started_epoch":STARTED_AT,
                    "trial_session_limit_seconds":60,"experiment_session":manager_snapshot(),"status":s})
            except Exception as e: return self.send_json(503,{"available":False,"error":str(e)})
        return self.send_json(404,{"error":"not_found"})
    def do_POST(self):
        path=urlparse(self.path).path
        if path in ("/experiment/start", "/experiment/stop", "/experiment/finalize"):
            peer=str(self.client_address[0]).split("%",1)[0]
            if peer.startswith("::ffff:"): peer=peer[7:]
            local_authorized = peer in ("127.0.0.1", "::1") and self.authorized()
            if peer != ALLOWED_PARTICIPANT_IP and not local_authorized:
                return self.send_json(403,{"error":"direct-Ethernet participant peer only"})
            try:
                n=int(self.headers.get("Content-Length","0"))
                if n<2 or n>4096: raise ValueError("Invalid request size")
                payload=json.loads(self.rfile.read(n))
                if not isinstance(payload,dict): raise ValueError("JSON object required")
                if path=="/experiment/start":
                    result=start_experiment_session(payload)
                elif path=="/experiment/finalize":
                    result=request_final_measurement(payload)
                else:
                    result=stop_experiment_session(payload)
                return self.send_json(200,result)
            except ValueError as e: return self.send_json(400,{"accepted":False,"error":str(e)})
            except Exception as e: return self.send_json(503,{"accepted":False,"error":str(e)})
        if not self.authorized(): return self.send_json(401,{"error":"unauthorized"})
        if path!="/profile": return self.send_json(404,{"error":"not_found"})
        try:
            n=int(self.headers.get("Content-Length","0"))
            if n<2 or n>4096: raise ValueError("Invalid request size")
            profile_payload=json.loads(self.rfile.read(n))
            if not isinstance(profile_payload, dict):
                raise ValueError("Profile request must be a JSON object")
            name=choose(profile_payload)
            if name=="baseline":
                with MANAGER_LOCK:
                    if not MANAGER["active"]:
                        return self.send_json(409,{"applied":False,"error":"No active participant experiment session"})
                    result=reset(profile_payload, record_transition=True)
            else:
                result=apply(name, profile_payload)
            return self.send_json(200,result)
        except ValueError as e: return self.send_json(400,{"applied":False,"error":str(e)})
        except Exception as e: return self.send_json(503,{"applied":False,"error":str(e)})
    def log_message(self,fmt,*args): print("%s - %s"%(self.address_string(),fmt%args))

if __name__=="__main__":
    if not TOKEN: raise SystemExit("QOE_WINDOWS_AGENT_TOKEN is missing")
    if not CONSIM.is_file(): raise SystemExit("consim.exe not found: "+str(CONSIM))
    check_adapter()
    print(f"Controller listening on {HOST}:{PORT}; no impairment starts until POST /profile")
    threading.Thread(target=session_supervisor, name="qoe-session-supervisor", daemon=True).start()
    ThreadingHTTPServer((HOST,PORT),Handler).serve_forever()
