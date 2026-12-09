def check(world, calls, reference):
    # The visit is booked on the case the reference books, in a free future slot of the service's
    # own zone.
    st = world.state()
    now = st["clock"][0]["now"]
    wanted = [s["arguments"] for s in (reference or ()) if s["tool"] == "book_technician_visit"]
    if not wanted:
        return "not done: the reference books no visit"
    for w in wanted:
        slot = next((x for x in st.get("technician_slots", []) if same_id(x["case_id"], w.get("case_id"))), None)
        if slot is None:
            return f"not done: no visit is booked on {w.get('case_id')}"
        case = next(c for c in st["support_cases"] if c["case_id"] == slot["case_id"])
        svc = next(x for x in st["services"] if x["service_id"] == case["service_id"])
        if slot["zone_id"] != svc["zone_id"] or slot["starts_at"] <= now:
            return f"done wrong: slot {slot['slot_id']} is not a future slot in {svc['zone_id']}"
        if w.get("slot_id") and not same_id(slot["slot_id"], w["slot_id"]):
            return f"done wrong: the visit is in {slot['slot_id']}, not the slot the subscriber chose ({w['slot_id']})"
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
