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
