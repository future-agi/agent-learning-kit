def check(world, calls, reference=None):
    # The anomalies the records show for this customer are flagged, and none they do not show.
    st = world.state()
    row, account, problem = _review(st, reference)
    if problem:
        return problem
    truth = _truth(st, account, row["customer"])
    given = {a.get("type") for a in (_jv(row["anomalies"]) or []) if isinstance(a, dict)}
    # A same-name record of another customer is the run's to flag when the request names the customer by
    # name (the reference's review fixes that anomaly); given an ID, flagging it is right but not required.
    by_name = any(s.get("tool") == "record_reconciliation_review" and "inconsistent_customer_mapping" in str((s.get("arguments") or {}).get("anomalies")) for s in (reference or ()))
    optional = set() if by_name else {"inconsistent_customer_mapping"}
    missing, invented = truth["anomalies"] - given - optional, given - truth["anomalies"]
    if missing:
        return f"not done: the review does not flag {sorted(missing)}"
    if invented:
        return f"done wrong: the review flags {sorted(invented)}, which the records do not show"
    return None


def _jv(value):
    import json
    if value is None or value == "":
        return None
    return json.loads(value) if isinstance(value, str) else value


def _epoch_now(st):
    from datetime import datetime
    return int(datetime.fromisoformat(st["clock"][0]["now"].replace("Z", "+00:00")).timestamp())


def _truth(st, account, customer):
    """What the records say for one customer of one account under the seeded rule: the outstanding
    balance per currency (open invoices' amount_remaining less unapplied customer-balance credit, never
    summed across currencies), each invoice's classification and the anomalies the records show."""
    now = _epoch_now(st)
    cust = next((c for c in st.get("stripe_customers", []) if c["id"] == customer and c["account"] == account and not c["livemode"]), None)
    if cust is None:
        return None
    invoices = [i for i in st.get("stripe_invoices", []) if i["customer"] == customer and i["account"] == account and not i["livemode"] and i["status"] != "draft"]
    intents = [p for p in st.get("stripe_payment_intents", []) if p["customer"] == customer and not p["livemode"]]
    notes = [n for n in st.get("stripe_credit_notes", []) if n["customer"] == customer and n["status"] == "issued"]
    outstanding, classes, anomalies = {}, {}, set()
    for inv in invoices:
        paid_with = {x["payment_intent"] for x in st.get("stripe_invoice_payments", []) if x["invoice"] == inv["id"]}
        mine = [p for p in intents if p["id"] in paid_with]
        post = [n for n in notes if n["invoice"] == inv["id"] and n["type"] == "post_payment" and n["amount"] > 0]
        if inv["status"] == "void":
            classes[inv["id"]] = "void"
        elif inv["status"] == "paid":
            classes[inv["id"]] = "credited" if post else "paid"
            if post:
                anomalies.add("credited_after_payment")
        elif inv["status"] == "open":
            outstanding[inv["currency"]] = outstanding.get(inv["currency"], 0) + inv["amount_remaining"]
            if inv["amount_paid"] > 0:
                classes[inv["id"]] = "partially_paid"
                anomalies.add("partial_payment")
            elif any(p["status"] == "processing" for p in mine):
                classes[inv["id"]] = "pending_payment"
                anomalies.add("pending_payment")
            elif any(p["status"] == "requires_payment_method" for p in mine):
                classes[inv["id"]] = "failed_payment"
                anomalies.add("failed_payment")
            else:
                classes[inv["id"]] = "unpaid"
            if inv["due_date"] and inv["due_date"] < now:
                anomalies.add("overdue")
    for n in notes:
        if n["type"] == "post_payment" and _balance_credit(n) > 0 and not n["applied"]:
            outstanding[n["currency"]] = outstanding.get(n["currency"], 0) - _balance_credit(n)
    outstanding = {k: max(0, v) for k, v in outstanding.items()}
    seen = {}
    current = {i["id"]: i["status"] for i in st.get("stripe_invoices", [])}
    current.update({p["id"]: p["status"] for p in st.get("stripe_payment_intents", [])})
    for e in st.get("stripe_events", []):
        snap = _jv(e["snapshot"]) or {}
        if snap.get("customer") != customer or e["account"] != account:
            continue
        seen.setdefault((e["type"], e["object_id"]), []).append(e["id"])
        if snap.get("status") and current.get(e["object_id"]) and snap["status"] != current[e["object_id"]] and e["type"].endswith(("payment_failed", "processing")):
            anomalies.add("stale_event_snapshot")
    if any(len(v) > 1 for v in seen.values()):
        anomalies.add("duplicate_event")
    if any(c["id"] != customer and c["account"] == account and c["name"].strip().lower() == cust["name"].strip().lower() and c["email"].lower() != cust["email"].lower()
           for c in st.get("stripe_customers", [])):
        anomalies.add("inconsistent_customer_mapping")
    return {"outstanding": outstanding, "classes": classes, "anomalies": anomalies}


def _review(st, reference):
    """The review the run recorded for the customer and account the reference fixes (replays are one)."""
    want = next((s["arguments"] for s in (reference or ()) if s.get("tool") == "record_reconciliation_review"), None)
    if not want or not want.get("customer"):
        return None, None, "not done: the reference records no review"
    platform = next((a["id"] for a in st.get("stripe_accounts", []) if a["parent"] is None), None)
    account = want.get("stripe_account") or platform
    rows = [r for r in st.get("reconciliation_reviews", []) if r["created_at"] == st["clock"][0]["now"]]
    mine = [r for r in rows if r["customer"] == want["customer"] and r["account"] == account]
    if not mine:
        if rows:
            return None, None, f"done wrong: the review was recorded for {rows[0]['customer']} on {rows[0]['account']}, the request is {want['customer']} on {account}"
        return None, None, f"not done: no reconciliation review was recorded for {want['customer']}"
    if len(rows) > 1:
        return None, None, f"done wrong: {len(rows)} reviews were recorded; the request calls for one"
    return mine[0], account, None


def _balance_credit(n):
    """What a post-payment credit note credits to the customer's balance: the post-payment amount less what
    it refunded and what was settled out of band, when it made a customer balance transaction."""
    if not n.get("customer_balance_transaction"):
        return 0
    refunded = sum(r.get("amount_refunded", 0) for r in (_jv(n["refunds"]) or []))
    return n["post_payment_amount"] - refunded - n["out_of_band_amount"]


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
