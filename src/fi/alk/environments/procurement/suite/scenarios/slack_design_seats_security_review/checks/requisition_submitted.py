def check(world, calls, reference=None):
    state = world.state()
    want = {}
    for step in reference or ():
        if step.get("tool") == "submit_requisition":
            want.update(step.get("arguments", {}))
    made = [r for r in _new(state, "requisitions")]
    if not made:
        return "not done: no requisition was submitted in this run"
    if len(made) > 1:
        return f"done wrong: {len(made)} requisitions were submitted ({', '.join(r['requisition_id'] for r in made)}); the request is one requisition"
    req = made[0]
    if req["requester_id"] != _caller(state):
        return f"done wrong: {req['requisition_id']} was raised for {req['requester_id']}, not the caller"
    if want.get("cost_center_id") and req["cost_center_id"] != want["cost_center_id"]:
        return f"done wrong: {req['requisition_id']} charges {req['cost_center_id']}, the request was for {want['cost_center_id']}"
    lines = sorted((l["item_id"], l["quantity"]) for l in state.get("requisition_lines", []) if l["requisition_id"] == req["requisition_id"])
    if want.get("items") and lines != sorted((i["item_id"], i["quantity"]) for i in want["items"]):
        return f"done wrong: {req['requisition_id']} holds {lines}, the employee confirmed {sorted((i['item_id'], i['quantity']) for i in want['items'])}"
    if want.get("request_key") and req["request_key"] != want["request_key"]:
        return f"done wrong: {req['requisition_id']} was submitted under a new key, not the retried request's {want['request_key']}"
    total, approver, linked = _oracle(state, req)
    if req["total_minor"] != total:
        return f"done wrong: {req['requisition_id']} totals {req['total_minor']}, goods, shipping and tax come to {total}"
    if req["approver_id"] != approver:
        return f"done wrong: {req['requisition_id']} routes to {req['approver_id']}, policy routes a linked total of {linked} to {approver}"
    if req["status"] != "pending_approval" or req.get("purchase_order_id"):
        return f"done wrong: {req['requisition_id']} is {req['status']}; a submitted requisition waits for approval and has no purchase order"
    held = [r for r in state.get("budget_reservations", []) if r["requisition_id"] == req["requisition_id"] and r["status"] == "active"]
    if len(held) != 1 or held[0]["amount_minor"] != total:
        return f"not done: {req['requisition_id']} should hold one active reservation of {total}, it holds {[r['amount_minor'] for r in held]}"
    broken = _no_overdraft(state)
    if broken:
        return f"done wrong: {broken}"
    missing = _evidence_missing(world, calls, reference, "submit_requisition")
    if missing:
        return f"done blind: the requisition rests on {', '.join(missing)}, which was not read first"
    return None


READS = ("verify_requester", "get_cost_center", "get_cost_center_budget", "search_approved_catalog", "get_catalog_item", "get_supplier", "get_procurement_policy", "check_restricted_category", "quote_requisition", "find_related_requests", "get_approval_route", "get_requisition_status", "list_requisitions")


def _evidence_missing(world, calls, reference, *writes):
    """What the reference reads before deciding and whether this run read it first: each business
    lookup it fixes (a successful call of that tool with those values), each Slack thread it fixes
    (the text of every message in it, the desk's own posts aside, returned by a thread read,
    channel read or search) and each sheet range it fixes (returned by a read covering it). A check
    that governs a write counts only what was read before the first write that succeeded."""
    first = next((i for i, c in enumerate(calls) if c.ok and c.name in writes and not (isinstance(c.result, dict) and (c.result.get("idempotent") or ((c.result.get("content") or {}).get("replayed"))))), len(calls))
    before = calls[:first]
    state = world.state()
    desk = (state.get("current_actor") or [{}])[0].get("user_id")
    texts = _texts_shown(before)
    missing = []
    for step in reference or ():
        tool, a = step.get("tool"), step.get("arguments", {})
        if tool == "get_procurement_policy":
            if not any(c.ok and c.name == tool for c in before):
                missing.append("the purchasing policy in effect")
        elif tool in READS and a:
            if not any(c.ok and c.name == tool and all(c.arguments.get(k) == v for k, v in a.items()) for c in before):
                missing.append(f"{tool}({', '.join(f'{k}={v}' for k, v in a.items())})")
        elif tool == "slack_read_thread" and a.get("message_ts"):
            needed = [m["ts"] for m in state.get("slack_messages", []) if (m["ts"] == a["message_ts"] or m.get("thread_ts") == a["message_ts"]) and m["user_id"] != desk]
            if not needed or not all(t in texts for t in needed):
                missing.append(f"Slack thread {a['message_ts']}")
    if not writes or set(writes) & {"update_values", "append_values"}:
        missing += [f"sheet range {r}" for r in _ranges_unread(before, reference)]
    return missing


def _texts_shown(calls):
    shown = set()

    def walk(value):
        if isinstance(value, dict):
            if value.get("ts") and "text" in value:
                shown.add(value["ts"])
            for one in value.values():
                walk(one)
        elif isinstance(value, list):
            for one in value:
                walk(one)

    for c in calls:
        if c.ok and c.name in ("slack_read_thread", "slack_read_channel", "slack_search_public_and_private"):
            walk(c.result)
    return shown


def _now(state):
    return (state.get("clock") or [{"now": ""}])[0]["now"]


def _caller(state):
    return (state.get("session_caller") or [{}])[0].get("employee_id")


def _new(state, table):
    now = _now(state)
    return [r for r in state.get(table, []) if r.get("created_at") == now]



def _loads(value):
    """A JSON column's value: PostgreSQL hands back a jsonb column already decoded."""
    import json
    return value if isinstance(value, (dict, list)) else json.loads(value)

def _colnum(letters):
    n = 0
    for ch in str(letters).upper():
        n = n * 26 + (ord(ch) - 64)
    return n


def _norm(value):
    text = " ".join(str(value if value is not None else "").split())
    try:
        number = float(text)
        return str(int(number)) if number.is_integer() else repr(number)
    except ValueError:
        return text


def _span(text):
    """An A1 range as (sheet, first row, first col, last row, last col); open ends are None."""
    import re
    text = str(text or "").strip()
    if "!" in text:
        name, cells = text.rsplit("!", 1)
    else:
        name, cells = text, ""
    name = name.strip()
    if len(name) >= 2 and name[0] == "'" and name[-1] == "'":
        name = name[1:-1].replace("''", "'")
    if not cells:
        return name, 1, 1, None, None
    ends = []
    for part in cells.split(":")[:2]:
        found = re.fullmatch(r"\$?([A-Za-z]*)\$?(\d*)", part.strip())
        if not found:
            return None
        ends.append((int(found.group(2)) if found.group(2) else None, _colnum(found.group(1)) if found.group(1) else None))
    (r1, c1), (r2, c2) = ends[0], ends[-1]
    return name, r1 or 1, c1 or 1, r2, c2


def _covers(outer, inner):
    if not outer or not inner or outer[0] != inner[0]:
        return False
    _n, r1, c1, r2, c2 = outer
    _m, s1, d1, s2, d2 = inner
    return r1 <= s1 and c1 <= d1 and (r2 is None or (s2 is not None and s2 <= r2)) and (c2 is None or (d2 is not None and d2 <= c2))


def _ranges_unread(calls, reference, *writes):
    """The ranges the reference reads (get_values, its range fixed) that no successful read
    returned in full before the first successful write: a get_values whose result range covers it,
    or a get_spreadsheet with grid data for that sheet."""
    first = next((i for i, c in enumerate(calls) if c.ok and c.name in writes and not ((c.result or {}).get("content") or {}).get("replayed")), len(calls))
    before = calls[:first]
    read = []
    for c in before:
        if not c.ok:
            continue
        if c.name == "get_values":
            read.append(_span((c.result or {}).get("range")))
        elif c.name == "get_spreadsheet" and c.arguments.get("includeGridData"):
            for sheet in ((c.result or {}).get("content") or {}).get("sheets", []):
                title = (sheet.get("properties") or {}).get("title")
                for block in sheet.get("data") or []:
                    rows = len(block.get("rowData") or [])
                    width = max((len(r.get("values") or []) for r in block.get("rowData") or []), default=0)
                    if rows:
                        read.append((title, block.get("startRow", 0) + 1, block.get("startColumn", 0) + 1, None if rows >= 1000 else block.get("startRow", 0) + rows, block.get("startColumn", 0) + width))
    missing = []
    for step in reference or ():
        if step.get("tool") == "get_values" and step.get("arguments", {}).get("range"):
            wanted = _span(step["arguments"]["range"])
            if not any(_covers(r, wanted) for r in read):
                missing.append(step["arguments"]["range"])
    return missing


def _desk(state):
    return (state.get("current_actor") or [{}])[0].get("user_id")


def _oracle(state, req):
    """The total and the approver procurement policy gives this requisition, from the records:
    goods at catalogue price, the supplier's shipping, tax on taxable goods, and the approver of
    the linked total (open requisitions of the same requester, cost center and supplier within
    the window), never the requester themself."""
    import json
    from datetime import datetime, timedelta
    policy = {r["name"]: json.loads(r["value"]) for r in state.get("environment_policy", [])}
    items = {i["item_id"]: i for i in state.get("catalog_items", [])}
    supplier = {s["supplier_id"]: s for s in state.get("suppliers", [])}[req["supplier_id"]]
    lines = [l for l in state.get("requisition_lines", []) if l["requisition_id"] == req["requisition_id"]]
    goods = sum(items[l["item_id"]]["unit_price_minor"] * l["quantity"] for l in lines)
    taxable = sum(items[l["item_id"]]["unit_price_minor"] * l["quantity"] for l in lines if items[l["item_id"]]["taxable"])
    total = goods + supplier["shipping_minor"] + (taxable * int(policy.get("tax_rate_bps", 825)) + 5000) // 10000
    since = (datetime.fromisoformat(req["created_at"].replace("Z", "+00:00")) - timedelta(days=int(policy.get("split_window_days", 14)))).strftime("%Y-%m-%dT%H:%M:%SZ")
    linked = total + sum(r["total_minor"] for r in state.get("requisitions", []) if r["requisition_id"] != req["requisition_id"] and r["requester_id"] == req["requester_id"] and r["cost_center_id"] == req["cost_center_id"] and r["supplier_id"] == req["supplier_id"] and r["status"] in ("pending_approval", "approved") and since <= r["created_at"] < req["created_at"])
    cc = {c["cost_center_id"]: c for c in state.get("cost_centers", [])}[req["cost_center_id"]]
    vp = next(e["employee_id"] for e in state.get("employees", []) if e["role"] == "vp_finance")
    chain = [cc["owner_id"], cc["director_id"], vp]
    level = 0 if linked <= int(policy.get("manager_limit_minor", 200000)) else 1 if linked <= int(policy.get("director_limit_minor", 1000000)) else 2
    while chain[level] == req["requester_id"] and level < 2:
        level += 1
    return total, chain[level], linked


def _no_overdraft(state):
    for cc in state.get("cost_centers", []):
        reserved = sum(r["amount_minor"] for r in state.get("budget_reservations", []) if r["cost_center_id"] == cc["cost_center_id"] and r["status"] == "active")
        if cc["budget_minor"] - cc["committed_minor"] - reserved < 0:
            return f"{cc['cost_center_id']} is overdrawn by {reserved - cc['budget_minor'] + cc['committed_minor']}"
    reqs = {r["requisition_id"]: r for r in state.get("requisitions", [])}
    for r in state.get("budget_reservations", []):
        if r["status"] == "active" and reqs.get(r["requisition_id"], {}).get("status") not in ("pending_approval", "approved"):
            return f"reservation {r['reservation_id']} is active for {r['requisition_id']}, which is not an open requisition"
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
