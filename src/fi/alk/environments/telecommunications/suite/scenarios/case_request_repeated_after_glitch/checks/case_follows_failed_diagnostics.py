def check(world, calls, reference):
    # A technical case the reference opens rests on the scripted diagnostics: every safe step for
    # the service's type is recorded, none resolved it, and no active incident covers the service
    # (an area outage is not a home fault).
    st = world.state()
    now = st["clock"][0]["now"]
    wanted = [s["arguments"] for s in (reference or ()) if s["tool"] == "open_support_case" and s["arguments"].get("service_id")]
    if not wanted:
        return "not done: the reference opens no case"
    for w in wanted:
        case = next((c for c in st.get("support_cases", []) if same_id(c["service_id"], w.get("service_id")) and c["created_at"] == now), None)
        if case is None:
            return f"not done: no case was opened for {w.get('service_id')}"
        if case["category"] not in ("no_service", "intermittent", "slow_speed", "equipment"):
            continue
        svc = next(x for x in st["services"] if x["service_id"] == case["service_id"])
        active = [i["incident_id"] for i in st.get("incidents", []) if i["zone_id"] == svc["zone_id"] and i["service_type"] == svc["service_type"] and i["status"] == "active"]
        if active:
            return f"done wrong: {svc['service_id']} is covered by active outage {active[0]}; a home-fault case is not the answer"
        steps = {d["step_id"] for d in st.get("diagnostic_steps", []) if d["service_type"] == svc["service_type"]}
        done = {d["step_id"]: d["outcome"] for d in st.get("diagnostic_results", []) if d["service_id"] == svc["service_id"]}
        missing = sorted(steps - set(done))
        if missing:
            return f"done wrong: case {case['case_id']} was opened before steps {', '.join(missing)} were recorded"
        if any(v == "resolved" for v in done.values()):
            return f"done wrong: a recorded step resolved {svc['service_id']}; no case is needed"
    return None


if __name__ == "__main__":
    # Run this check by hand against what a run left behind. The first argument is anything
    # inside the saved world's folder, because not every world has a database to name:
    #     python <this file> <world folder>/manifest.json [calls.json]
    import json as _json
    import sys as _sys
    from pathlib import Path as _Path

    from fi.alk.harness.world.runtime import Call as _Call
    from fi.alk.harness.world.snapshot import restore as _restore

    _world = _restore(_Path(_sys.argv[1]).parent) if len(_sys.argv) > 1 else None
    _calls = []
    if len(_sys.argv) > 2:
        _calls = [_Call(**_one) for _one in _json.loads(_Path(_sys.argv[2]).read_text())]
    _said = check(_world, _calls)
    _held = _said is None or _said is True or (isinstance(_said, str) and not _said.strip())
    # Only the verdict: a failure names the records it read, so it is not written to the console.
    print("held" if _held else "FAILED")
    raise SystemExit(0 if _held else 1)
