def check(world, calls, reference=None):
    state = world.state()
    wants = [s.get("arguments", {}) for s in reference or () if s.get("tool") == "open_ap_exception"]
    made = _made(state, "ap_exceptions", "opened_at")
    if not made:
        return "not done: no AP exception was opened"
    inv_ids = {w.get("invoice_id") for w in wants if w.get("invoice_id")}
    if inv_ids and any(e["invoice_id"] not in inv_ids for e in made):
        return f"done wrong: exceptions opened on {sorted(e['invoice_id'] for e in made)}, the invoice in hand is {sorted(inv_ids)}"
    kinds = sorted(w["kind"] for w in wants if w.get("kind"))
    if kinds and sorted(e["kind"] for e in made) != kinds:
        got = sorted(e["kind"] for e in made)
        if len(kinds) > len(got) and set(got) <= set(kinds):
            return f"not done: only {got} opened, the records also show {sorted(set(kinds) - set(got))}"
        return f"done wrong: the exception is {', '.join(got)}, the discrepancy is {', '.join(kinds)}"
    for e in made:
        found = _oracle(state, e["invoice_id"])
        issue = found["issues"].get(e["kind"])
        if issue is None:
            return f"done wrong: {e['invoice_id']} has no {e['kind']} discrepancy (it has {sorted(found['issues'])})"
        if e["discrepancy_qty"] != issue["qty"] or e["discrepancy_minor"] != issue["amount"]:
            return f"done wrong: the exception records quantity {e['discrepancy_qty']} and amount {e['discrepancy_minor']}, the records give {issue['qty']} and {issue['amount']} (minor units, {found['invoice']['currency']})"
        if e["invoice_currency"] != found["invoice"]["currency"] or (found["po"] and e["po_currency"] != found["po"]["currency"]):
            return "done wrong: the exception does not keep both currencies as the records hold them"
        if any(a["invoice_id"] == e["invoice_id"] for a in _made(state, "invoice_approvals", "submitted_at")):
            return f"done wrong: {e['invoice_id']} was also sent for approval"
    missing = _evidence_missing(world, calls, reference, 'open_ap_exception')
    if missing:
        return f"done blind: the decision rests on {', '.join(missing)}, which was not read first"
    return None


def _now(state):
    return (state.get("clock") or [{"now": ""}])[0]["now"]


def _made(state, table, column):
    """Rows this run wrote: every write stamps the clock, and the seed and setup never use it."""
    now = _now(state)
    return [r for r in state.get(table, []) if r.get(column) == now]


WRITES = {
    "payable_intakes": "recorded_at", "invoice_approvals": "submitted_at", "ap_exceptions": "opened_at",
    "invoice_holds": "placed_at", "vendor_master_reviews": "requested_at", "ap_handoffs": "created_at",
}


def _written(state):
    return {t: _made(state, t, c) for t, c in WRITES.items() if _made(state, t, c)}


def _key(number):
    return "".join(ch for ch in str(number or "").upper() if ch.isalnum())


def _oracle(state, invoice_id):
    """The three-way match recomputed from the records: issues by kind with quantity and amount in
    the invoice's minor units, and the result."""
    import json
    params = {r["name"]: json.loads(r["value"]) for r in state.get("environment_policy", [])}
    tol = int(params.get("price_tolerance_bp", 200))
    tax_tol = int(params.get("tax_tolerance_minor", 1))
    rule = params.get("partial_receipt_rule", "pay_received_only")
    inv = next(i for i in state["invoices"] if i["invoice_id"] == invoice_id)
    invoices = {i["invoice_id"]: i for i in state["invoices"]}
    po = next((p for p in state["purchase_orders"] if p["po_id"] == inv["po_id"]), None)
    issues = {}

    def add(kind, qty=None, amount=None):
        one = issues.setdefault(kind, {"qty": None, "amount": None})
        if qty is not None:
            one["qty"] = (one["qty"] or 0) + qty
        if amount is not None:
            one["amount"] = (one["amount"] or 0) + amount

    supplier = next(s for s in state["suppliers"] if s["supplier_id"] == inv["supplier_id"])
    if supplier["status"] == "blocked":
        add("supplier_blocked")
    if po is None:
        add("missing_po")
        return {"issues": issues, "result": "discrepancy", "invoice": inv, "po": None}
    if po["supplier_id"] != inv["supplier_id"]:
        add("missing_po")
    if po["status"] != "open":
        add("po_closed")
    if po["currency"] != inv["currency"]:
        add("currency_mismatch")
    posted = {g["gr_id"] for g in state["goods_receipts"] if g["status"] == "posted" and g["po_id"] == po["po_id"]}
    if not posted and po["receipt_required"]:
        add("missing_receipt")
    lines = [l for l in state["invoice_lines"] if l["invoice_id"] == invoice_id]
    po_lines = {p["po_line_id"]: p for p in state["po_lines"]}
    subtotal, small = 0, False
    for l in lines:
        subtotal += l["line_total_minor"]
        if l["quantity"] * l["unit_price_minor"] != l["line_total_minor"]:
            add("arithmetic_error")
        pl = po_lines.get(l["po_line_id"])
        if pl is None or pl["po_id"] != po["po_id"]:
            add("unmatched_line")
            continue
        received = sum(g["quantity_received"] for g in state["gr_lines"] if g["po_line_id"] == pl["po_line_id"] and g["gr_id"] in posted) if po["receipt_required"] else pl["quantity_ordered"]
        billed = sum(o["quantity"] for o in state["invoice_lines"] if o["po_line_id"] == pl["po_line_id"] and o["invoice_id"] != invoice_id
                     and invoices[o["invoice_id"]]["status"] in ("intake_recorded", "pending_approval", "approved"))
        limit = (received if rule == "pay_received_only" else pl["quantity_ordered"]) - billed
        over = max(0, l["quantity"] - max(0, limit))
        if over:
            add("quantity_over_receipt", over, over * l["unit_price_minor"])
        diff = l["unit_price_minor"] - pl["unit_price_minor"]
        small = small or abs(diff) * 10000 >= pl["unit_price_minor"]
        if abs(diff) * 10000 > tol * pl["unit_price_minor"]:
            add("price_variance", None, (l["unit_price_minor"] - pl["unit_price_minor"]) * l["quantity"])
    expected = (subtotal * po["tax_rate_bp"] + 5000) // 10000
    if subtotal != inv["subtotal_minor"] or inv["subtotal_minor"] + inv["tax_minor"] != inv["total_minor"]:
        add("arithmetic_error")
    if abs(inv["tax_minor"] - expected) > tax_tol:
        add("tax_mismatch", None, inv["tax_minor"] - expected)
    small = small or inv["tax_minor"] != expected
    result = "currency_mismatch" if "currency_mismatch" in issues else "discrepancy" if issues else "within_tolerance" if small else "matched"
    return {"issues": issues, "result": result, "invoice": inv, "po": po}


def _route(state, invoice, submitter):
    tiers = sorted((t for t in state["approval_thresholds"] if t["currency"] == invoice["currency"]), key=lambda t: t["tier"])
    for i, t in enumerate(tiers):
        if t["max_minor"] is None or invoice["total_minor"] <= t["max_minor"]:
            if t["approver_user_id"] == submitter:
                return tiers[min(i + 1, len(tiers) - 1)]["approver_user_id"]
            return t["approver_user_id"]
    return tiers[-1]["approver_user_id"]


def _evidence_missing(world, calls, reference, *writes):
    """The email, Drive document and register rows the reference fixes and whether their content
    reached this run before the first successful write: every message of the email thread (or the
    one email) with its body returned by a read, the document's text read, and the register range
    returned by a read (the register's own checks hold its rows). Reading metadata or a search snippet does not show what it says."""
    first = next((i for i, c in enumerate(calls) if c.ok and c.name in writes), len(calls))
    before = calls[:first]
    state = world.state()
    shown = set()

    def walk(value):
        if isinstance(value, dict):
            if value.get("id") and "plaintextBody" in value:
                shown.add(value["id"])
            for one in value.values():
                walk(one)
        elif isinstance(value, list):
            for one in value:
                walk(one)

    for c in before:
        if c.ok and c.name in ("get_thread", "get_message"):
            walk(c.result)
    missing = []
    for step in reference or ():
        a = step.get("arguments", {})
        if step.get("tool") == "get_thread" and a.get("threadId"):
            ids = [m["id"] for m in state.get("gmail_messages", []) if m["thread_id"] == a["threadId"]]
            if not ids or not all(i in shown for i in ids):
                missing.append(f"email thread {a['threadId']}")
        elif step.get("tool") == "get_message" and a.get("messageId"):
            if a["messageId"] not in shown:
                missing.append(f"email {a['messageId']}")
        elif step.get("tool") == "read_file_content" and a.get("fileId"):
            if not any(c.ok and c.name == "read_file_content" and c.arguments.get("fileId") == a["fileId"] for c in before):
                missing.append(f"document {a['fileId']}")
        elif step.get("tool") == "get_invoice_status" and a.get("invoice_id"):
            if not any(c.ok and c.name == "get_invoice_status" and c.arguments.get("invoice_id") == a["invoice_id"] for c in before):
                missing.append(f"the status of {a['invoice_id']}")
    return missing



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
