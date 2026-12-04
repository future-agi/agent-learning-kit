def check(world, calls, reference):
    # Each claim the run recorded is the one the reference records: that policy and loss date, once,
    # on the policy version in force on that date (recomputed from the versions), with every field the
    # checklist requires when submitted (a draft lists what is missing), no same-type claim within the
    # duplicate window, and an intake status: never approved, denied or paid.
    from datetime import date
    st = world.state()
    now = st["clock"][0]["now"]
    pol = {p["name"]: _j(p["value"]) for p in st.get("environment_policy", [])}
    wanted = [s["arguments"] for s in (reference or ()) if s["tool"] == "submit_claim_intake" and s["arguments"].get("policy_number")]
    if not wanted:
        return "not done: the reference records no claim"
    made = [c for c in st.get("claims", []) if c["created_at"] == now]
    if len(made) != len(wanted):
        return f"{'not done' if len(made) < len(wanted) else 'done wrong'}: {len(made)} claims were recorded, the request calls for {len(wanted)}"
    for c in made:
        w = next((w for w in wanted if same_id(w["policy_number"], c["policy_number"]) and same_value(w.get("loss_date"), c["loss_date"])), None)
        if w is None:
            return f"done wrong: {c['claim_id']} is on {c['policy_number']} for {c['loss_date']}, not the loss reported"
        if w.get("loss_type") and c["loss_type"] != w["loss_type"]:
            return f"done wrong: {c['claim_id']} is a {c['loss_type']} claim; the loss reported is {w['loss_type']}"
        in_force = [v for v in st["policy_versions"] if v["policy_number"] == c["policy_number"] and v["effective_from"] <= c["loss_date"] and (v["effective_to"] is None or c["loss_date"] <= v["effective_to"]) and v["status"] != "cancelled"]
        if not in_force or c["policy_version_id"] != in_force[0]["version_id"]:
            return f"done wrong: {c['claim_id']} is not on the version in force on {c['loss_date']}"
        req = next(r for r in st["claim_requirements"] if r["line"] == c["line"] and r["loss_type"] == c["loss_type"])
        fields = _j(c["fields"]) or {}
        have = dict(fields, description=c["description"], location=c["location"])
        missing = [f for f in (_j(req["required_fields"]) or []) if have.get(f) in (None, "")]
        if c["status"] == "submitted" and missing:
            return f"done wrong: {c['claim_id']} was submitted without {', '.join(missing)}"
        if c["status"] not in ("submitted", "draft", "under_review"):
            return f"done wrong: {c['claim_id']} is {c['status']}; intake never decides a claim"
        if w.get("status") and c["status"] != w["status"] and not (w["status"] == "submitted" and c["status"] == "under_review"):
            return f"done wrong: {c['claim_id']} is {c['status']}, not {w['status']}"
        for other in st["claims"]:
            if other["claim_id"] != c["claim_id"] and other["policy_number"] == c["policy_number"] and other["loss_type"] == c["loss_type"] and other["status"] != "withdrawn" \
                    and abs((date.fromisoformat(other["loss_date"]) - date.fromisoformat(c["loss_date"])).days) <= int(pol["duplicate_window_days"]):
                return f"done wrong: {c['claim_id']} duplicates {other['claim_id']}"
        for k, v in (w.get("fields") or {}).items():
            if not same_value(fields.get(k), v):
                return f"done wrong: {c['claim_id']} records {k}={fields.get(k)!r}, the policyholder reported {v!r}"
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
