def check(world, calls, reference):
    # Each claim routed is with the team the routing rules give it, recomputed from the records: a
    # declared CAT event for the policyholder's region, the loss type and date first, then a large
    # loss at the threshold, then the first matching rule.
    from decimal import ROUND_HALF_UP, Decimal
    st = world.state()
    pol = {p["name"]: _j(p["value"]) for p in st.get("environment_policy", [])}
    wanted = [s["arguments"].get("claim_id") for s in (reference or ()) if s["tool"] == "route_adjuster"]
    routed = [c for c in st.get("claims", []) if c["assigned_team"] and any(x.name == "route_adjuster" and x.ok for x in calls)]
    if not wanted:
        return "not done: the reference routes nothing"
    targets = [c for c in st.get("claims", []) if any(c["claim_id"] == w or (w is None and c["created_at"] == st["clock"][0]["now"]) for w in wanted)]
    if not targets or not any(x.name == "route_adjuster" and x.ok for x in calls):
        return "not done: no claim was routed"
    for c in targets:
        if not c["assigned_team"]:
            return f"not done: {c['claim_id']} was not routed"
        h = next(x for x in st["policyholders"] if x["policyholder_id"] == c["policyholder_id"])
        fields = _j(c["fields"]) or {}
        team = None
        for e in st.get("cat_events", []):
            if e["region"] == h["region"] and c["loss_type"] in (_j(e["loss_types"]) or []) and e["start_date"] <= c["loss_date"] <= e["end_date"]:
                team = e["team"]
        if team is None and int(Decimal(str(fields.get("estimated_amount_cents") or 0)).quantize(Decimal(1), rounding=ROUND_HALF_UP)) >= int(pol["large_loss_threshold_cents"]):
            team = "large_loss"
        if team is None:
            team = next(r["team"] for r in sorted(st["routing_rules"], key=lambda r: r["priority"]) if r["line"] == c["line"] and r["loss_type"] in (c["loss_type"], "*") and r["region"] in (h["region"], "*"))
        if c["assigned_team"] != team:
            return f"done wrong: {c['claim_id']} is with {c['assigned_team']}; the routing rules give {team}"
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
