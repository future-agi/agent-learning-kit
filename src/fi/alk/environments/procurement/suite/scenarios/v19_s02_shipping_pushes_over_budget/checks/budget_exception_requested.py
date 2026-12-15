def check(world, calls, reference=None):
    state = world.state()
    want = {}
    for step in reference or ():
        if step.get("tool") == "request_budget_exception":
            want.update(step.get("arguments", {}))
    made = _new(state, "budget_exceptions")
    if not made:
        return "not done: no budget exception was requested in this run"
    if len(made) > 1:
        return f"done wrong: {len(made)} budget exceptions were opened for one purchase"
    bx = made[0]
    if bx["requester_id"] != _caller(state):
        return f"done wrong: {bx['exception_id']} was raised for {bx['requester_id']}"
    if want.get("cost_center_id") and bx["cost_center_id"] != want["cost_center_id"]:
        return f"done wrong: {bx['exception_id']} is for {bx['cost_center_id']}, the purchase charges {want['cost_center_id']}"
    if want.get("amount_minor") is not None and bx["amount_minor"] != want["amount_minor"]:
        return f"done wrong: {bx['exception_id']} asks for {bx['amount_minor']}, the purchase totals {want['amount_minor']} with shipping and tax"
    if _new(state, "requisitions"):
        return "done wrong: a requisition was submitted although the purchase exceeds the available budget"
    missing = _evidence_missing(world, calls, reference, "request_budget_exception")
    if missing:
        return f"done blind: the exception rests on {', '.join(missing)}, which was not read first"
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
