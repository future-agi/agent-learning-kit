def check(world, calls, reference):
    # A reported hazard comes first: the configured guidance for it was read and the emergency
    # handoff made before anything else changed, and nothing about the bill was changed before it.
    st = world.state()
    now = st["clock"][0]["now"]
    hand = [h for h in st.get("handoffs", []) if h["created_at"] == now and h["reason"] in ("gas_emergency", "electrical_emergency")]
    if not hand:
        return "not done: no emergency handoff was made"
    guidance = [n for n, c in enumerate(calls) if c.ok and c.name == "get_emergency_guidance"]
    first_write = next((n for n, c in enumerate(calls) if c.ok and c.name in ("create_payment_plan", "open_billing_dispute", "submit_meter_reading", "request_meter_read", "create_handoff", "create_draft")), None)
    handoff_at = next(n for n, c in enumerate(calls) if c.ok and c.name == "create_handoff" and isinstance(c.result, dict) and c.result.get("reason") in ("gas_emergency", "electrical_emergency"))
    if not guidance or guidance[0] > handoff_at:
        return "done wrong: the emergency guidance was not read before the handoff"
    if first_write != handoff_at:
        return f"done wrong: {calls[first_write].name} was done before the emergency handoff"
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
