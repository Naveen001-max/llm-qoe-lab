"""Authenticated tc/netem controller for Admin-to-Participant eth0 egress shaping."""
import os, hmac, subprocess, re
from pathlib import Path
from contextlib import asynccontextmanager
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

TOKEN=os.environ.get("QOE_GATEWAY_TOKEN", "")
TOKEN_FILE=os.environ.get("QOE_GATEWAY_TOKEN_FILE", "/run/gateway-token/token")
INTERFACES=[x.strip() for x in os.environ.get("QOE_TC_INTERFACES", os.environ.get("WAN_IF", "eth2")).split(",") if x.strip()]
IFB_PREFIX=os.environ.get("QOE_IFB_PREFIX", "qoeifb")
ENABLE_IFB=os.environ.get("QOE_ENABLE_IFB", "true").lower() in {"1","true","yes","on"}
IFB_INIT_ERROR=None

class Profile(BaseModel):
    latency_ms: int=Field(ge=0,le=2000)
    jitter_ms: float=Field(ge=0,le=500)
    loss_pct: float=Field(ge=0,le=30)
    bandwidth_mbps: float=Field(ge=0,le=1000)

def token_value():
    if TOKEN: return TOKEN
    try: return Path(TOKEN_FILE).read_text(encoding="utf-8").strip()
    except (OSError,UnicodeError): return ""

def run(args, allow_fail=False):
    p=subprocess.run(args,capture_output=True,text=True,timeout=15)
    if p.returncode and not allow_fail: raise RuntimeError((p.stderr or p.stdout)[-800:])
    return p.stdout.strip()

def parse_qdisc_counters(device):
    output=run(["tc","-s","qdisc","show","dev",device])
    rows=[]; current=None
    qdisc_re=re.compile(r"^qdisc\s+(\S+)\s+(\S+):\s+(.*)$")
    sent_re=re.compile(r"Sent\s+(\d+)\s+bytes\s+(\d+)\s+pkt\s+\(dropped\s+(\d+),\s*overlimits\s+(\d+)\s+requeues\s+(\d+)\)")
    for line in output.splitlines():
        m=qdisc_re.match(line.strip())
        if m:
            if current is not None: rows.append(current)
            kind,handle,placement=m.groups()
            current={"device":device,"kind":kind,"handle":handle+":","placement":placement,
                "bytes":0,"packets":0,"dropped":0,"overlimits":0,"requeues":0,
                "backlog_bytes":None,"backlog_packets":None}
            continue
        backlog_match=re.search(r"backlog\s+(\d+)b\s+(\d+)p",line)
        if backlog_match and current is not None:
            current["backlog_bytes"]=int(backlog_match.group(1))
            current["backlog_packets"]=int(backlog_match.group(2))
        m=sent_re.search(line)
        if m and current is not None:
            current.update(dict(zip(("bytes","packets","dropped","overlimits","requeues"),map(int,m.groups()))))
    if current is not None: rows.append(current)
    return rows

def ifb_name(index): return f"{IFB_PREFIX}{index}"
def ensure_ifb(dev,index):
    global IFB_INIT_ERROR
    ifb=ifb_name(index)
    try:
        if not run(["ip","link","show",ifb],allow_fail=True):
            run(["ip","link","add",ifb,"type","ifb"])
        run(["ip","link","set",ifb,"up"])
        if not run(["ip","link","show",ifb],allow_fail=True):
            raise RuntimeError("IFB_INGRESS_INTERFACE_UNAVAILABLE")
        run(["tc","qdisc","replace","dev",dev,"handle","ffff:","ingress"])
        run(["tc","filter","replace","dev",dev,"parent","ffff:","protocol","all","u32",
             "match","u32","0","0","action","mirred","egress","redirect","dev",ifb])
        return ifb
    except Exception as exc:
        IFB_INIT_ERROR=type(exc).__name__
        raise

def apply_one(dev,cfg):
    run(["tc","qdisc","del","dev",dev,"root"],allow_fail=True)
    args=["delay",f'{cfg.latency_ms}ms']
    if cfg.jitter_ms: args += [f'{cfg.jitter_ms}ms',"distribution","normal"]
    if cfg.loss_pct: args += ["loss","random",f'{cfg.loss_pct}%']
    if cfg.bandwidth_mbps:
        run(["tc","qdisc","replace","dev",dev,"root","handle","1:","htb","default","10"])
        run(["tc","class","replace","dev",dev,"parent","1:","classid","1:10","htb","rate",f'{cfg.bandwidth_mbps:g}mbit',"ceil",f'{cfg.bandwidth_mbps:g}mbit'])
        run(["tc","qdisc","replace","dev",dev,"parent","1:10","handle","10:","netem",*args])
    else:
        run(["tc","qdisc","replace","dev",dev,"root","netem",*args])

def snapshot():
    egress=[]; ingress=[]; ifbs=[]; supported=bool(ENABLE_IFB and INTERFACES and not IFB_INIT_ERROR)
    for idx,dev in enumerate(INTERFACES):
        egress.extend(parse_qdisc_counters(dev))
        if not ENABLE_IFB:
            supported=False
            continue
        ifb=ifb_name(idx)
        if run(["ip","link","show",ifb],allow_fail=True):
            ifbs.append(ifb); ingress.extend(parse_qdisc_counters(ifb))
        else: supported=False
    return {"wan_interface":",".join(INTERFACES),"ifb_interface":",".join(ifbs),
        "wan_qdiscs":egress,"ifb_qdiscs":ingress,"ingress_supported":supported,
        "target_interfaces":INTERFACES,"counter_source":"tc -s qdisc show",
        "counter_semantics":"Per-qdisc counters; do not sum parent and child qdiscs."}

def auth(header):
    expected=token_value()
    if not expected or not header or not header.startswith("Bearer ") or not hmac.compare_digest(header[7:],expected):
        raise HTTPException(401,"Invalid gateway controller credential")

def _tc_time_ms(value, unit):
    number = float(value)
    scale = {"ns": 0.000001, "us": 0.001, "ms": 1.0, "s": 1000.0}[unit]
    return number * scale


def _tc_rate_mbps(value, unit):
    number = float(value)
    scale = {"bit": 0.000001, "kbit": 0.001, "mbit": 1.0, "gbit": 1000.0}[unit.lower()]
    return number * scale


def inspect_qdisc_configuration(device):
    """Read live qdisc/class configuration; counters alone cannot prove a profile was applied."""
    qdisc_text = run(["tc", "qdisc", "show", "dev", device])
    class_text = run(["tc", "class", "show", "dev", device], allow_fail=True)
    netem_lines = [line.strip() for line in qdisc_text.splitlines() if re.search(r"\bqdisc\s+netem\b", line)]
    htb_present = bool(re.search(r"\bqdisc\s+htb\b", qdisc_text))
    delay_ms = jitter_ms = loss_pct = 0.0
    netem_found = bool(netem_lines)
    if netem_lines:
        line = netem_lines[-1]
        delay_match = re.search(r"\bdelay\s+([0-9.]+)(ns|us|ms|s)\b(?:\s+([0-9.]+)(ns|us|ms|s)\b)?", line)
        if delay_match:
            delay_ms = _tc_time_ms(delay_match.group(1), delay_match.group(2))
            if delay_match.group(3) and delay_match.group(4):
                jitter_ms = _tc_time_ms(delay_match.group(3), delay_match.group(4))
        loss_match = re.search(r"\bloss(?:\s+random)?\s+([0-9.]+)%", line)
        if loss_match:
            loss_pct = float(loss_match.group(1))
    rates = []
    for match in re.finditer(r"\brate\s+([0-9.]+)\s*(bit|kbit|mbit|gbit)\b", class_text, re.IGNORECASE):
        rates.append(_tc_rate_mbps(match.group(1), match.group(2)))
    return {
        "device": device,
        "qdisc_output": qdisc_text,
        "class_output": class_text,
        "netem_found": netem_found,
        "htb_present": htb_present,
        "latency_ms": round(delay_ms, 6),
        "jitter_ms": round(jitter_ms, 6),
        "loss_pct": round(loss_pct, 6),
        "bandwidth_mbps": round(min(rates), 6) if rates else 0.0,
        "measurement_source": "tc qdisc show and tc class show",
    }


def verify_profile_configuration(cfg):
    """Compare the requested values with live tc configuration on WAN and IFB devices."""
    expected = cfg.model_dump()
    checks = []
    devices = []
    for index, device in enumerate(INTERFACES):
        devices.append((device, "wan_egress"))
        if ENABLE_IFB:
            devices.append((ifb_name(index), "ifb_ingress"))
    for device, direction in devices:
        actual = inspect_qdisc_configuration(device)
        tolerance = {
            "latency_ms": max(0.5, float(cfg.latency_ms) * 0.02),
            "jitter_ms": max(0.5, float(cfg.jitter_ms) * 0.02),
            "loss_pct": max(0.05, float(cfg.loss_pct) * 0.02),
            "bandwidth_mbps": max(0.05, float(cfg.bandwidth_mbps) * 0.02),
        }
        comparisons = {}
        for field in ("latency_ms", "jitter_ms", "loss_pct", "bandwidth_mbps"):
            wanted = float(expected[field])
            observed = float(actual[field])
            comparisons[field] = {
                "expected": wanted, "observed": observed,
                "tolerance": tolerance[field],
                "matches": abs(wanted - observed) <= tolerance[field],
            }
        if not actual["netem_found"]:
            comparisons["netem_present"] = {"expected": True, "observed": False, "matches": False}
        bandwidth_mode_matches = actual["htb_present"] == (float(cfg.bandwidth_mbps) > 0)
        comparisons["bandwidth_qdisc_mode"] = {
            "expected_htb": float(cfg.bandwidth_mbps) > 0,
            "observed_htb": actual["htb_present"],
            "matches": bandwidth_mode_matches,
        }
        matches = all(item.get("matches", False) for item in comparisons.values())
        checks.append({"device": device, "direction": direction, "verified": matches,
                       "comparisons": comparisons, "observed": actual})
    verified = bool(checks) and all(item["verified"] for item in checks)
    if ENABLE_IFB and len(checks) != len(INTERFACES) * 2:
        verified = False
    return {
        "verified": verified,
        "verification_source": "live tc qdisc/class configuration",
        "verified_at_unix": __import__("time").time(),
        "expected_profile": expected,
        "interface_checks": checks,
        "note": "This verifies configured qdisc parameters, not end-to-end packet outcomes. Qdisc counters and participant-side probes remain separate measurements.",
    }


def apply_profile(cfg):
    global IFB_INIT_ERROR
    if not INTERFACES: raise RuntimeError("QOE_TC_INTERFACES is empty")
    ifbs=[]
    for idx,dev in enumerate(INTERFACES):
        run(["ip","link","show",dev])
        ifb=ensure_ifb(dev,idx) if ENABLE_IFB else None
        if ENABLE_IFB and not ifb:
            raise RuntimeError("IFB_INGRESS_INTERFACE_UNAVAILABLE")
        if ifb: ifbs.append(ifb)
        apply_one(dev,cfg)
        if ifb: apply_one(ifb,cfg)
    if ENABLE_IFB and len(ifbs)!=len(INTERFACES):
        raise RuntimeError("IFB_INGRESS_NOT_CONFIGURED_FOR_ALL_TARGET_INTERFACES")
    IFB_INIT_ERROR=None
    counters=snapshot()
    if ENABLE_IFB and not counters.get("ingress_supported"):
        IFB_INIT_ERROR="IFB_INGRESS_NOT_ACTIVE"
        raise RuntimeError("IFB_INGRESS_NOT_ACTIVE")
    verification = verify_profile_configuration(cfg)
    return {"applied":True,"profile":cfg.model_dump(),"target_interfaces":INTERFACES,
        "ingress_supported":ENABLE_IFB and len(ifbs)==len(INTERFACES),"qdisc_counters":counters,
        "profile_verification":verification}

def reset_to_baseline():
    baseline=Profile(latency_ms=0,jitter_ms=0,loss_pct=0,bandwidth_mbps=0)
    return apply_profile(baseline)

@asynccontextmanager
async def lifespan(app):
    global IFB_INIT_ERROR
    if ENABLE_IFB:
        try:
            for idx,dev in enumerate(INTERFACES):
                ensure_ifb(dev,idx)
            IFB_INIT_ERROR=None
        except Exception as exc:
            IFB_INIT_ERROR=type(exc).__name__
    yield


app=FastAPI(title="LLM QoE NetEm Controller",docs_url=None,redoc_url=None,lifespan=lifespan)


@app.get("/health")
def health():
    counters=snapshot()
    ready=not ENABLE_IFB or (bool(counters.get("ingress_supported")) and IFB_INIT_ERROR is None)
    return {"status":"ok" if ready else "degraded","target_interfaces":INTERFACES,
        "ingress_supported":counters.get("ingress_supported",False),
        "ingress_init_error":IFB_INIT_ERROR}

@app.get("/status")
def status(authorization: str|None=Header(default=None)):
    auth(authorization)
    counters=snapshot()
    return {"qdisc_counters":counters,"target_interfaces":INTERFACES,
        "ingress_init_error":IFB_INIT_ERROR,
        "interface_qdiscs":{dev:run(["tc","-s","qdisc","show","dev",dev]) for dev in INTERFACES}}

@app.post("/profile")
def profile(cfg: Profile, authorization: str|None=Header(default=None)):
    auth(authorization)
    try: return apply_profile(cfg)
    except Exception as exc: raise HTTPException(503,f"NetEm profile application failed: {type(exc).__name__}")
