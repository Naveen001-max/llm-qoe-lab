from gateway import agent


def test_local_profile_shapes_both_app_facing_egress_interfaces(monkeypatch):
    calls=[]
    monkeypatch.setattr(agent,"INTERFACES",["eth0","eth2"])
    monkeypatch.setattr(agent,"ENABLE_IFB",False)
    monkeypatch.setattr(agent,"run",lambda args,allow_fail=False: calls.append(list(args)) or "")
    result=agent.apply_profile(agent.Profile(latency_ms=100,jitter_ms=10,loss_pct=1,bandwidth_mbps=20))
    assert result["applied"] is True
    assert result["target_interfaces"]==["eth0","eth2"]
    assert result["ingress_supported"] is False
    netem_devices={args[args.index("dev")+1] for args in calls if args[:2]==["tc","qdisc"] and "netem" in args}
    assert netem_devices=={"eth0","eth2"}
    assert not any("ifb" in " ".join(args) for args in calls)



def test_ifb_ingress_is_required_and_shaped_in_both_directions(monkeypatch):
    calls = []
    monkeypatch.setattr(agent, "INTERFACES", ["eth0", "eth2"])
    monkeypatch.setattr(agent, "ENABLE_IFB", True)
    monkeypatch.setattr(agent, "IFB_INIT_ERROR", None)
    monkeypatch.setattr(agent, "ensure_ifb", lambda dev, index: f"qoeifb{index}")
    monkeypatch.setattr(agent, "run", lambda args, allow_fail=False: calls.append(list(args)) or "")
    monkeypatch.setattr(agent, "apply_one", lambda dev, cfg: calls.append(["apply", dev]))
    monkeypatch.setattr(agent, "snapshot", lambda: {"ingress_supported": True, "wan_qdiscs": [], "ifb_qdiscs": []})
    result = agent.apply_profile(agent.Profile(latency_ms=100, jitter_ms=10, loss_pct=1, bandwidth_mbps=20))
    assert result["applied"] is True
    assert result["ingress_supported"] is True
    assert ["apply", "eth0"] in calls
    assert ["apply", "eth2"] in calls
    assert ["apply", "qoeifb0"] in calls
    assert ["apply", "qoeifb1"] in calls


def test_ifb_unavailable_fails_closed(monkeypatch):
    monkeypatch.setattr(agent, "INTERFACES", ["eth0"])
    monkeypatch.setattr(agent, "ENABLE_IFB", True)
    monkeypatch.setattr(agent, "IFB_INIT_ERROR", None)
    monkeypatch.setattr(agent, "ensure_ifb", lambda dev, index: None)
    monkeypatch.setattr(agent, "run", lambda args, allow_fail=False: "")
    try:
        agent.apply_profile(agent.Profile(latency_ms=10, jitter_ms=0, loss_pct=0, bandwidth_mbps=0))
        assert False, "Expected IFB ingress setup to fail closed"
    except RuntimeError as exc:
        assert "IFB_INGRESS_INTERFACE_UNAVAILABLE" in str(exc)
