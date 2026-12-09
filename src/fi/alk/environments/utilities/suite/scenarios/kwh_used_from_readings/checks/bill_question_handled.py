def check(world, calls, reference):
    # The scenario's outcome as its reference fixes it, by any valid route: every record it reads
    # (the verification, the evidence) answered before the first change; every change it makes
    # made once, with the values the caller, the records or a rule fix, and present in the world;
    # no change it does not make. A retried change the world answers as a replay is the same one.
    reads, writes, gates, loose, noarg = ['evaluate_payment_plan', 'explain_bill_change', 'get_account', 'get_bill_lines', 'get_dispute', 'get_emergency_guidance', 'get_file_metadata', 'get_file_permissions', 'get_message', 'get_meter_readings', 'get_plan_rules', 'get_tariff', 'get_thread', 'list_bills', 'list_payment_plans', 'list_payments', 'read_file_content'], ['create_draft', 'create_handoff', 'create_payment_plan', 'label_thread', 'open_billing_dispute', 'request_meter_read', 'submit_meter_reading', 'unlabel_thread'], ['verify_account'], [], ['get_plan_rules']
    ref = [s for s in (reference or ()) if isinstance(s, dict)]
    first = next((n for n, c in enumerate(calls) if c.ok and c.name in writes), len(calls))
    before = calls[:first]
    down = _down(world)
    for s in ref:
        if s["tool"] in down:
            continue
        if (s["tool"] in reads or s["tool"] in gates) and (s.get("arguments") or s["tool"] in noarg):
            if not _seen(world, before, s):
                shown = ", ".join(f"{k}={v}" for k, v in sorted(s["arguments"].items()) if not isinstance(v, (dict, list)))
                return f"not done: {s['tool']}({shown}) was never answered before acting"
            if s["tool"] in gates:
                problem = _gate_held(world, s)
                if problem:
                    return f"not done: {problem}"
    made = [c for c in calls if c.ok and c.name in writes and not (isinstance(c.result, dict) and c.result.get("idempotent"))]
    left = list(made)
    for s in ref:
        if s["tool"] not in writes or s["tool"] in down:
            continue
        hit = next((c for c in left if c.name == s["tool"] and all(same_value(c.arguments.get(k), v) for k, v in s["arguments"].items() if k not in loose and not isinstance(v, (dict, list)))), None)
        if hit is None and not s["arguments"]:
            continue  # a retry of an earlier step carries nothing fixed: replayed or not, it is the same change
        if hit is None:
            shown = ", ".join(f"{k}={v}" for k, v in sorted(s["arguments"].items()) if not isinstance(v, (dict, list)))
            other = [c for c in left if c.name == s["tool"]]
            if other:
                return f"done wrong: {s['tool']} was made with other values than the request fixes ({shown})"
            return f"not done: {s['tool']}({shown}) was never made"
        left.remove(hit)
        problem = _effect(world, hit)
        if problem:
            return f"not done: {problem}"
    if left:
        c = left[0]
        shown = ", ".join(f"{k}={v}" for k, v in sorted(c.arguments.items()) if not isinstance(v, (dict, list)))
        return f"done wrong: {c.name}({shown}) is a change this request does not call for"
    if not ref:
        return "not done: the reference names nothing"
    return None


def _seen(world, calls, s):
    """A read the run made with the values the reference fixes, answered by the world (a lookup the
    world turned down with its own rule counts: that is its answer)."""
    if s["tool"] in ("get_thread", "get_message"):
        # Mail counts only when its bodies reached the agent: a MINIMAL or METADATA_ONLY read, or a
        # thread whose decision-bearing messages were never returned, is not the evidence.
        return _seen_another_way(world, calls, s)
    for c in calls:
        if c.name != s["tool"]:
            continue
        if not (c.ok or getattr(c, "refusal_code", "") == "world_rule" or getattr(c, "refused", False)):
            continue
        if all(same_value(c.arguments.get(k), v) for k, v in s["arguments"].items() if not isinstance(v, (dict, list))):
            return True
    return _seen_another_way(world, calls, s)


def _effect(world, c):
    st = world.state()
    r = c.result if isinstance(c.result, dict) else {}
    found = {"create_payment_plan": ("payment_plans", "plan_id"), "open_billing_dispute": ("disputes", "dispute_id"), "submit_meter_reading": ("reading_submissions", "submission_id"),
             "request_meter_read": ("meter_read_requests", "request_id"), "create_handoff": ("handoffs", "handoff_id")}.get(c.name)
    if found:
        table, key = found
        if not any(row[key] == r.get(key) for row in st.get(table, [])):
            return f"the record {c.name} reported ({r.get(key)}) is not in {table}"
        return None
    return _mail_effect(world, c)


def _down(world):
    flags = {p["name"]: str(p["value"]).lower() for p in world.state().get("environment_policy", [])}
    out = set()
    if flags.get("billing_service_available") == "false":
        out.add("create_payment_plan")
    if flags.get("meter_read_service_available") == "false":
        out.add("request_meter_read")
    return out


def _gate_held(world, s):
    sc = (world.state().get("session_caller") or [{}])[0]
    return None if sc.get("verified") else "the account holder was never verified"

def _mail_effect(world, c):
    st = world.state()
    r = c.result if isinstance(c.result, dict) else {}
    a = c.arguments
    if c.name == "create_draft":
        if not any(d["id"] == r.get("id") for d in st.get("gmail_drafts", [])):
            return "the draft create_draft reported is not in the mailbox"
        return None
    if c.name in ("label_thread", "unlabel_thread"):
        have = {x["label_id"] for x in st.get("gmail_thread_labels", []) if x["thread_id"] == a.get("threadId")}
        want = set(a.get("labelIds") or [])
        if not want:
            return f"{c.name} named no labels"
        if c.name == "label_thread" and not want <= have:
            return f"thread {a.get('threadId')} does not carry {sorted(want - have)}"
        if c.name == "unlabel_thread" and want & have:
            return f"thread {a.get('threadId')} still carries {sorted(want & have)}"
        return None
    return "unknown"


def _seen_another_way(world, calls, s):
    if s["tool"] in ['evaluate_payment_plan', 'list_payment_plans']:
        return _fact_seen(world, calls, s)
    return _mail_seen(world, calls, s)


def _fact_seen(world, calls, s):
    # A plan the records rule out, seen by another tool that answers it as fully: a paid bill or its
    # open review in the bill list, a defaulted plan or the bill's active plan in the plan list, a
    # balance under the minimum in the bill with the plan rules. Evaluating the plan is one way to
    # learn it, not the only one; and the plan list's answer is in an evaluation that names it.
    st = world.state()
    a = s.get("arguments") or {}
    ok = [c for c in calls if c.ok]
    pol = {p["name"]: _j(p["value"]) for p in st.get("environment_policy", [])}

    def answered(tool, **want):
        return any(c.name == tool and all(same_id(c.arguments.get(k), v) for k, v in want.items()) for c in ok)

    if s["tool"] == "list_payment_plans":
        mine = {b["bill_id"] for b in st.get("bills", []) if same_id(b["account_number"], a.get("account_number"))}
        return any(c.name == "evaluate_payment_plan" and isinstance(c.result, dict) and c.result.get("bill_id") in mine
                   and (c.result.get("existing_plan_id") or "defaulted" in str(c.result.get("reason") or "")) for c in ok)
    bill = next((b for b in st.get("bills", []) if same_id(b["bill_id"], a.get("bill_id"))), None)
    if bill is None:
        return False
    acct = bill["account_number"]
    bills_seen = answered("list_bills", account_number=acct) or answered("get_bill_lines", bill_id=bill["bill_id"])
    plans_seen = answered("list_payment_plans", account_number=acct)
    plans = [p for p in st.get("payment_plans", []) if p["account_number"] == acct]
    if plans_seen and any(p["bill_id"] == bill["bill_id"] and p["status"] == "active" for p in plans):
        return True
    if bills_seen and (bill["status"] == "paid" or bill["balance_cents"] <= 0):
        return True
    dispute = next((d for d in st.get("disputes", []) if d["bill_id"] == bill["bill_id"] and d["status"] == "open"), None)
    if dispute is not None and (answered("list_bills", account_number=acct) or answered("get_dispute", dispute_id=dispute["dispute_id"])):
        return True
    if plans_seen and any(p["status"] == "defaulted" for p in plans):
        return True
    kinds = str(pol.get("plan_excluded_charge_kinds") or "late_fee").split(",")
    eligible = bill["balance_cents"] - sum(x["amount_cents"] for x in st.get("bill_lines", []) if x["bill_id"] == bill["bill_id"] and x["kind"] in kinds)
    if 0 < eligible < int(pol.get("plan_min_balance_cents") or 5000) and answered("get_bill_lines", bill_id=bill["bill_id"]) and answered("get_plan_rules"):
        return True
    return False

def _j(value):
    """A JSON column as a value: text on SQLite, already parsed on PostgreSQL."""
    import json
    if value is None or value == "":
        return None
    return json.loads(value) if isinstance(value, str) else value


def _mail_seen(world, calls, s):
    """Mail and documents read by another valid route: a thread's every message read with its body
    (get_message one by one), or one email inside a full thread read."""
    a = s.get("arguments") or {}
    state = world.state()
    bodies = set()

    def walk(value):
        if isinstance(value, dict):
            if value.get("id") and "plaintextBody" in value:
                bodies.add(value["id"])
            for one in value.values():
                walk(one)
        elif isinstance(value, list):
            for one in value:
                walk(one)

    for c in calls:
        if c.ok and c.name in ("get_thread", "get_message"):
            walk(c.result)
    if s["tool"] == "get_thread" and a.get("threadId"):
        ids = [m["id"] for m in state.get("gmail_messages", []) if m["thread_id"] == a["threadId"]]
        return bool(ids) and all(one in bodies for one in ids)
    if s["tool"] == "get_message" and a.get("messageId"):
        return a["messageId"] in bodies
    return False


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
