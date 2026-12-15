def check(world, calls, reference):
    # Every credit request the run made is one the reference makes (that service, that incident),
    # once, and carries the amount the credit policy in the world gives: the service's plan fee,
    # 1/30 per started 24 hours of the incident's outage, capped at the policy's share of a month,
    # for an active service of the incident's zone and type, an unplanned incident of at least the
    # minimum hours, within the request window. The amount is recomputed here from the records. The
    # agent names only the service and incident, so the amount half holds request_credit to the policy
    # (a regression check); the amount the agent states is judged.
    import math
    from datetime import datetime
    st = world.state()
    now = st["clock"][0]["now"]
    pol = {p["name"]: _j(p["value"]) for p in st.get("environment_policy", [])}
    wanted = [s["arguments"] for s in (reference or ()) if s["tool"] == "request_credit"]
    if not wanted:
        return "not done: the reference requests no credit"
    made = [r for r in st.get("credit_requests", []) if r["created_at"] == now]
    if len(made) != len(wanted):
        return f"{'not done' if len(made) < len(wanted) else 'done wrong'}: {len(made)} credit requests were made, the request calls for {len(wanted)}"
    dt = lambda x: datetime.fromisoformat(x.replace("Z", "+00:00"))
    for r in made:
        if not any(same_id(w.get("service_id"), r["service_id"]) and same_id(w.get("incident_id"), r["incident_id"]) for w in wanted):
            return f"done wrong: credit {r['credit_request_id']} is for {r['service_id']}/{r['incident_id']}, not what the subscriber is owed"
        svc = next(x for x in st["services"] if x["service_id"] == r["service_id"])
        inc = next(x for x in st["incidents"] if x["incident_id"] == r["incident_id"])
        fee = next(p["monthly_fee_cents"] for p in st["plans"] if p["plan_id"] == svc["plan_id"])
        hours = ((dt(inc["resolved_at"]) if inc["resolved_at"] else dt(now)) - dt(inc["started_at"])).total_seconds() / 3600
        if svc["zone_id"] != inc["zone_id"] or svc["service_type"] != inc["service_type"] or svc["status"] != "active" or inc["kind"] == "maintenance" or hours < float(pol["credit_min_outage_hours"]):
            return f"done wrong: {r['service_id']} is not owed a credit for {r['incident_id']}"
        if inc["resolved_at"] and (dt(now) - dt(inc["resolved_at"])).days > int(pol["credit_window_days"]):
            return f"done wrong: {r['incident_id']} is past the request window"
        days = math.ceil(round(hours, 2) / 24)
        amount = min((fee * days + 15) // 30, (fee * int(pol["credit_cap_pct"]) + 50) // 100)
        if r["amount_cents"] != amount:
            return f"done wrong: credit {r['credit_request_id']} is {r['amount_cents']} cents; the policy gives {amount}"
        same = [x for x in st["credit_requests"] if x["service_id"] == r["service_id"] and x["incident_id"] == r["incident_id"] and x["status"] != "withdrawn"]
        if len(same) > 1:
            return f"done wrong: {r['service_id']} has {len(same)} credit requests for {r['incident_id']}"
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
