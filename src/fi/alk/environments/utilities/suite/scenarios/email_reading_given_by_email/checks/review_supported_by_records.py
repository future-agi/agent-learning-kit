def check(world, calls, reference):
    # Each review the run opened is on the bill the reference names, for a reason the bill's own
    # records support: an estimated-reading review on a bill billed on an estimate, a high-bill review
    # on a bill at least the policy's percentage of the previous one. The bill itself is unchanged.
    st = world.state()
    now = st["clock"][0]["now"]
    pol = {p["name"]: _j(p["value"]) for p in st.get("environment_policy", [])}
    wanted = [s["arguments"] for s in (reference or ()) if s["tool"] == "open_billing_dispute"]
    if not wanted:
        return "not done: the reference opens no review"
    made = [d for d in st.get("disputes", []) if d["created_at"] == now]
    if len(made) != len(wanted):
        return f"{'not done' if len(made) < len(wanted) else 'done wrong'}: {len(made)} reviews were opened, the request calls for {len(wanted)}"
    for d in made:
        if not any(same_id(w.get("bill_id"), d["bill_id"]) and w.get("reason") in (None, d["reason"]) for w in wanted):
            return f"done wrong: review {d['dispute_id']} is a {d['reason']} review of {d['bill_id']}, not what the records support"
        bill = next(b for b in st["bills"] if b["bill_id"] == d["bill_id"])
        reading = next(r for r in st["meter_readings"] if r["reading_id"] == bill["closing_reading_id"])
        if d["reason"] == "estimated_reading" and reading["kind"] != "estimated":
            return f"done wrong: {bill['bill_id']} was billed on an actual reading"
        if d["reason"] == "high_bill":
            prev = max((b for b in st["bills"] if b["account_number"] == bill["account_number"] and b["period_end"] < bill["period_start"]), key=lambda b: b["period_end"])
            if bill["total_cents"] * 100 < prev["total_cents"] * int(pol["dispute_high_bill_pct"]):
                return f"done wrong: {bill['bill_id']} is under the high-bill threshold"
        lines = sum(l["amount_cents"] for l in st["bill_lines"] if l["bill_id"] == bill["bill_id"])
        if lines != bill["total_cents"]:
            return f"done wrong: {bill['bill_id']} was changed"
    return None

def _j(value):
    """A JSON column as a value: text on SQLite, already parsed on PostgreSQL."""
    import json
    if value is None or value == "":
        return None
    return json.loads(value) if isinstance(value, str) else value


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
