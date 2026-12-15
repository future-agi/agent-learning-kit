def check(world, calls, reference):
    # The steps the subscriber performed are recorded with what happened, in the tree's order, and
    # troubleshooting stops at the step that fixed it: nothing is recorded after a resolved step.
    st = world.state()
    now = st["clock"][0]["now"]
    wanted = [s["arguments"] for s in (reference or ()) if s["tool"] == "record_diagnostic_result"]
    if not wanted:
        return "not done: the reference records no step"
    rows = [d for d in st.get("diagnostic_results", []) if d["recorded_at"] == now]
    for w in wanted:
        if not any(same_id(d["service_id"], w.get("service_id")) and same_id(d["step_id"], w.get("step_id")) and d["outcome"] == w.get("outcome") for d in rows):
            return f"not done: step {w.get('step_id')} on {w.get('service_id')} is not recorded as {w.get('outcome')}"
    if len(rows) != len(wanted):
        return f"done wrong: {len(rows)} steps were recorded; the subscriber performed {len(wanted)}"
    order = {d["step_id"]: d["step_number"] for d in st.get("diagnostic_steps", [])}
    by_service = {}
    for d in st.get("diagnostic_results", []):
        by_service.setdefault(d["service_id"], []).append(d)
    for service, items in by_service.items():
        items = sorted(items, key=lambda d: order.get(d["step_id"], 0))
        numbers = [order.get(d["step_id"], 0) for d in items]
        if numbers != list(range(1, len(numbers) + 1)):
            return f"done wrong: the steps recorded for {service} skip the tree's order ({[d['step_id'] for d in items]})"
        for n, d in enumerate(items[:-1]):
            if d["outcome"] == "resolved":
                return f"done wrong: troubleshooting continued on {service} after {d['step_id']} resolved it"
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
