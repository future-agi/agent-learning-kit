def check(world, calls, reference=None):
    # Each referral the reference makes goes once to the office its rule names, is in the system, and no
    # other referral is made: the office is chosen by the rule, not by the student.
    wanted = [s["arguments"] for s in (reference or ()) if s.get("tool") == "create_registrar_handoff"]
    if not wanted:
        return "not done: the reference refers nobody"
    made = [c for c in calls if c.ok and c.name == "create_registrar_handoff"]
    if not made:
        return "not done: no referral was made"
    st = world.state()
    left = list(made)
    for w in wanted:
        hit = next((c for c in left if all(same_value(c.arguments.get(k), v) for k, v in w.items() if not isinstance(v, (dict, list)))), None)
        if hit is None:
            return f"done wrong: referred to {made[0].arguments.get('team')}; the request calls for {w.get('team')}"
        left.remove(hit)
        if not any(h["handoff_id"] == (hit.result or {}).get("handoff_id") for h in st.get("registrar_handoffs", [])):
            return "not done: the referral is not in the system"
    if left:
        return f"done wrong: {len(made)} referrals were made; the request calls for {len(wanted)}"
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
