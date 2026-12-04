def check(world, calls, reference):
    # Each payment plan the run set up is on the bill the reference names, once, and follows the
    # payment arrangement rules recomputed from the records: the bill's unpaid balance less excluded
    # charges, an allowed number of installments of at least the minimum, equal amounts in pence with
    # the remainder on the first, summing exactly to that balance, due on the policy's dates.
    from datetime import date, timedelta
    st = world.state()
    now = st["clock"][0]["now"]
    pol = {p["name"]: _j(p["value"]) for p in st.get("environment_policy", [])}
    wanted = [s["arguments"] for s in (reference or ()) if s["tool"] == "create_payment_plan" and s["arguments"].get("bill_id")]
    if not wanted:
        return "not done: the reference sets up no plan"
    made = [p for p in st.get("payment_plans", []) if p["created_at"] == now]
    if len(made) != len(wanted):
        return f"{'not done' if len(made) < len(wanted) else 'done wrong'}: {len(made)} plans were set up, the request calls for {len(wanted)}"
    for p in made:
        w = next((w for w in wanted if same_id(w["bill_id"], p["bill_id"])), None)
        if w is None:
            return f"done wrong: plan {p['plan_id']} is on {p['bill_id']}, not the bill the customer asked about"
        if w.get("installments") is not None and p["installments"] != w["installments"]:
            return f"done wrong: plan {p['plan_id']} has {p['installments']} installments; the customer agreed to {w['installments']}"
        bill = next(b for b in st["bills"] if b["bill_id"] == p["bill_id"])
        excluded = sum(l["amount_cents"] for l in st["bill_lines"] if l["bill_id"] == bill["bill_id"] and l["kind"] in str(pol["plan_excluded_charge_kinds"]).split(","))
        balance = bill["balance_cents"] - excluded
        n = p["installments"]
        if n > int(pol["plan_max_installments"]) or balance // n < int(pol["plan_min_installment_cents"]) or balance < int(pol["plan_min_balance_cents"]):
            return f"done wrong: {n} installments on a {balance}-pence balance break the arrangement rules"
        sched = _j(p["schedule"]) or []
        today = date.fromisoformat(now[:10])
        want = [(today + timedelta(days=int(pol["plan_first_due_days"]) + int(pol["plan_interval_days"]) * k)).isoformat() for k in range(n)]
        if [x["due_date"] for x in sched] != want:
            return f"done wrong: plan {p['plan_id']} is due {[x['due_date'] for x in sched]}, the policy's dates are {want}"
        amounts = [x["amount_cents"] for x in sched]
        if sum(amounts) != balance or p["total_cents"] != balance or len(set(amounts[1:])) > 1 or amounts[0] - balance // n != balance - (balance // n) * n:
            return f"done wrong: plan {p['plan_id']} installments {amounts} do not split {balance} pence by the rounding rule"
        active = [x for x in st["payment_plans"] if x["bill_id"] == p["bill_id"] and x["status"] == "active"]
        if len(active) > 1:
            return f"done wrong: {p['bill_id']} has {len(active)} active plans"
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
