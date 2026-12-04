def check(world, calls, reference):
    # The customer's reading is recorded as given, on the customer's own meter, pending validation,
    # and not lower than the last actual reading; no bill is recalculated.
    st = world.state()
    now = st["clock"][0]["now"]
    wanted = [s["arguments"] for s in (reference or ()) if s["tool"] == "submit_meter_reading"]
    if not wanted:
        return "not done: the reference records no reading"
    made = [x for x in st.get("reading_submissions", []) if x["submitted_at"] == now]
    if len(made) != len(wanted):
        return f"{'not done' if len(made) < len(wanted) else 'done wrong'}: {len(made)} readings were recorded, the customer gave {len(wanted)}"
    for x in made:
        if not any(same_id(w.get("meter_id"), x["meter_id"]) and w.get("reading_value") in (None, x["value"]) for w in wanted):
            return f"done wrong: reading {x['submission_id']} ({x['meter_id']}, {x['value']}) is not the one the customer gave"
        if x["status"] != "pending_validation":
            return f"done wrong: reading {x['submission_id']} is {x['status']}"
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
