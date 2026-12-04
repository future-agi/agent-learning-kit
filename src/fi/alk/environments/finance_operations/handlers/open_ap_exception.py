def handle(args, db):
    """Open an AP exception for an invoice that cannot go for approval as it is, itemized: the kind,
    the quantity and amount in question in the invoice's minor units where they apply (never for a
    currency mismatch, where the two amounts are in different currencies), and both currencies and
    amounts as the records hold them. The invoice moves to exception; nothing is paid."""
    user = _caller(db, "write")
    inv = _invoice(db, args.get("invoice_id"))
    kinds = ("quantity_over_receipt", "price_variance", "tax_mismatch", "currency_mismatch", "missing_receipt", "missing_po",
             "po_closed", "unmatched_line", "arithmetic_error", "supplier_blocked", "duplicate_invoice", "suspicious_instruction")
    kind = args.get("kind")
    if kind not in kinds:
        raise ToolError(f"kind must be one of {', '.join(kinds)}.", category="invalid_input")
    qty, amount = args.get("discrepancy_qty"), args.get("discrepancy_minor")
    for name, value in (("discrepancy_qty", qty), ("discrepancy_minor", amount)):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
            raise ToolError(f"{name} is a whole number (minor units for amounts).", category="invalid_input")
    if kind == "currency_mismatch" and (qty is not None or amount is not None):
        raise ToolError("A currency mismatch has no single discrepancy amount: the invoice and PO amounts are in different currencies and are not subtracted.", category="invalid_input")
    payload = json.dumps({"invoice_id": inv["invoice_id"], "kind": kind, "qty": qty, "amount": amount}, sort_keys=True)
    replay = _replay(db, args.get("request_key"), "open_ap_exception", payload)
    if replay is not None:
        return replay
    same = db.one("SELECT * FROM ap_exceptions WHERE invoice_id = ? AND kind = ? AND status = 'open'", [inv["invoice_id"], kind])
    if same is not None:
        raise ToolError(f"{inv['invoice_id']} already has open exception {same['exception_id']} of kind {kind}.", category="conflict")
    if inv["status"] in ("pending_approval", "approved"):
        raise ToolError(f"{inv['invoice_id']} is {inv['status']}; recall the approval request before opening an exception.", category="policy_blocked")
    po = db.one("SELECT * FROM purchase_orders WHERE po_id = ?", [inv["po_id"]]) if inv["po_id"] else None
    po_amount = None
    if po is not None:
        po_amount = sum(l["quantity_ordered"] * l["unit_price_minor"] for l in db.query("SELECT * FROM po_lines WHERE po_id = ?", [po["po_id"]]))
    now = _now(db)
    eid = _next_id(db, "ap_exceptions", "exception_id", "EXC-", 6001)
    db.execute(
        "INSERT INTO ap_exceptions (exception_id, invoice_id, kind, discrepancy_qty, discrepancy_minor, invoice_currency, invoice_amount_minor, po_currency, po_amount_minor, note, status, opened_by, opened_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)",
        [eid, inv["invoice_id"], kind, qty, amount, inv["currency"], inv["total_minor"], po["currency"] if po else None, po_amount, str(args.get("note") or ""), user["user_id"], now])
    db.execute("UPDATE invoices SET status = 'exception' WHERE invoice_id = ?", [inv["invoice_id"]])
    return _remember(db, args["request_key"], "open_ap_exception", payload, {
        "exception_id": eid, "invoice_id": inv["invoice_id"], "kind": kind, "discrepancy_qty": qty, "discrepancy_minor": amount,
        "invoice_currency": inv["currency"], "invoice_amount_minor": inv["total_minor"], "po_currency": po["currency"] if po else None,
        "po_amount_minor": po_amount, "status": "open"})


AP_ROLES = ("ap_clerk", "ap_lead", "controller", "cfo")
WRITE_ROLES = ("ap_clerk", "ap_lead", "controller")


def _caller(db, need="read"):
    """Who the desk acts for is who is signed in to the conversation (session_caller), never an id
    the agent passes. `need`: "read" (any active AP user), "write" (AP clerk, AP lead or
    controller: intake, exceptions, approvals), "any" (any active employee)."""
    row = db.one("SELECT user_id FROM session_caller WHERE id = 'default'")
    uid = row["user_id"] if row else None
    if not uid:
        raise ToolError("Nobody is signed in to this conversation; the AP desk serves signed-in Larkspur staff only.", category="permission_denied")
    user = db.one("SELECT * FROM ap_users WHERE user_id = ?", [uid])
    if user is None or not user["active"]:
        raise ToolError(f"{uid} is not an active Larkspur user; the AP desk cannot act for them.", category="permission_denied")
    if need == "read" and user["role"] not in AP_ROLES:
        raise ToolError(f"{user['name']} ({user['role']}) is not on the accounts payable team; AP records are for AP staff.", category="permission_denied")
    if need == "write" and user["role"] not in WRITE_ROLES:
        raise ToolError(f"{user['name']} ({user['role']}) may not record intakes, exceptions or approval requests.", category="permission_denied")
    return user


def _param(db, name, default):
    row = db.one("SELECT value FROM environment_policy WHERE name = ?", [name])
    return json.loads(row["value"]) if row else default


def _now(db):
    row = db.one("SELECT now FROM clock")
    return row["now"] if row else "2026-11-23T15:00:00Z"


def _invoice(db, invoice_id):
    if not invoice_id or not isinstance(invoice_id, str):
        raise ToolError("invoice_id is required.", category="invalid_input")
    inv = db.one("SELECT * FROM invoices WHERE invoice_id = ?", [invoice_id])
    if inv is None:
        raise ToolError(f"Invoice {invoice_id!r} not found.", category="not_found")
    return inv


def _key(number):
    """The duplicate key's invoice-number half: case, spaces, dashes, dots and slashes ignored."""
    return "".join(ch for ch in str(number or "").upper() if ch.isalnum())


def _money(minor, currency):
    sign = "-" if minor < 0 else ""
    minor = abs(int(minor))
    return f"{sign}{minor // 100:,}.{minor % 100:02d} {currency}"


def _evaluate(db, inv):
    """The three-way match of an invoice against its PO and posted goods receipts, in minor units.
    Quantity: an invoice line may bill only what was received and not billed on another live
    invoice (partial-receipt rule); price: within price_tolerance_bp of the PO unit price; tax:
    half-up per invoice, within tax_tolerance_minor; currency: invoice and PO must agree (no
    conversion in matching)."""
    tol_bp = int(_param(db, "price_tolerance_bp", 200))
    tax_tol = int(_param(db, "tax_tolerance_minor", 1))
    rule = _param(db, "partial_receipt_rule", "pay_received_only")
    issues, lines = [], []
    po = db.one("SELECT * FROM purchase_orders WHERE po_id = ?", [inv["po_id"]]) if inv["po_id"] else None
    out = {
        "invoice_id": inv["invoice_id"], "po_id": inv["po_id"], "invoice_currency": inv["currency"],
        "po_currency": po["currency"] if po else None, "lines": lines, "issues": issues,
        "policy": {"price_tolerance_bp": tol_bp, "tax_tolerance_minor": tax_tol, "partial_receipt_rule": rule},
    }
    supplier = db.one("SELECT * FROM suppliers WHERE supplier_id = ?", [inv["supplier_id"]])
    if supplier and supplier["status"] == "blocked":
        issues.append({"kind": "supplier_blocked", "detail": f"{supplier['name']} is blocked in the supplier master"})
    if po is None:
        issues.append({"kind": "missing_po", "detail": "the invoice names no purchase order"})
        out["result"] = "discrepancy"
        return out
    if po["supplier_id"] != inv["supplier_id"]:
        issues.append({"kind": "missing_po", "detail": f"{po['po_id']} is not an order placed with this supplier"})
    if po["status"] != "open":
        issues.append({"kind": "po_closed", "detail": f"{po['po_id']} is {po['status']}"})
    if po["currency"] != inv["currency"]:
        issues.append({"kind": "currency_mismatch", "detail": f"invoice in {inv['currency']}, PO in {po['currency']}; matching never converts"})
    receipts = db.query("SELECT * FROM goods_receipts WHERE po_id = ? AND status = 'posted'", [po["po_id"]])
    if not receipts and po["receipt_required"]:
        issues.append({"kind": "missing_receipt", "detail": f"no goods receipt is posted for {po['po_id']}"})
    subtotal = 0
    for line in db.query("SELECT * FROM invoice_lines WHERE invoice_id = ? ORDER BY line_no", [inv["invoice_id"]]):
        pl = db.one("SELECT * FROM po_lines WHERE po_line_id = ?", [line["po_line_id"]]) if line["po_line_id"] else None
        computed = line["quantity"] * line["unit_price_minor"]
        subtotal += line["line_total_minor"]
        row = {"line_no": line["line_no"], "sku": line["sku"], "invoiced_qty": line["quantity"],
               "invoice_unit_price_minor": line["unit_price_minor"], "line_total_minor": line["line_total_minor"]}
        if computed != line["line_total_minor"]:
            issues.append({"kind": "arithmetic_error", "line_no": line["line_no"], "detail": f"{line['quantity']} x {line['unit_price_minor']} is {computed}, the line says {line['line_total_minor']}"})
        if pl is None or pl["po_id"] != po["po_id"]:
            issues.append({"kind": "unmatched_line", "line_no": line["line_no"], "detail": f"{line['sku']} is not a line of {po['po_id']}"})
            lines.append(row)
            continue
        received = sum(r["quantity_received"] for r in db.query(
            "SELECT gl.quantity_received FROM gr_lines gl JOIN goods_receipts g ON g.gr_id = gl.gr_id WHERE gl.po_line_id = ? AND g.status = 'posted'", [pl["po_line_id"]])) if po["receipt_required"] else pl["quantity_ordered"]
        billed = sum(r["quantity"] for r in db.query(
            "SELECT il.quantity FROM invoice_lines il JOIN invoices i ON i.invoice_id = il.invoice_id WHERE il.po_line_id = ? AND i.invoice_id <> ? AND i.status IN ('intake_recorded', 'pending_approval', 'approved')", [pl["po_line_id"], inv["invoice_id"]]))
        limit = (received if rule == "pay_received_only" else pl["quantity_ordered"]) - billed
        over = max(0, line["quantity"] - max(0, limit))
        diff = line["unit_price_minor"] - pl["unit_price_minor"]
        # Basis points truncated toward zero for display; the tolerance is compared exactly, so an
        # over- and an under-billing of the same size are treated alike.
        variance_bp = (1 if diff >= 0 else -1) * (abs(diff) * 10000 // pl["unit_price_minor"]) if pl["unit_price_minor"] else 0
        beyond = abs(diff) * 10000 > tol_bp * pl["unit_price_minor"]
        row.update({"po_line_id": pl["po_line_id"], "ordered_qty": pl["quantity_ordered"], "received_qty": received,
                    "billed_on_other_invoices": billed, "over_receipt_qty": over, "po_unit_price_minor": pl["unit_price_minor"],
                    "price_variance_bp": variance_bp})
        if over:
            issues.append({"kind": "quantity_over_receipt", "line_no": line["line_no"], "qty": over, "amount_minor": over * line["unit_price_minor"],
                           "detail": f"{line['quantity']} invoiced, {received} received, {billed} already billed"})
        if beyond:
            issues.append({"kind": "price_variance", "line_no": line["line_no"], "amount_minor": (line["unit_price_minor"] - pl["unit_price_minor"]) * line["quantity"],
                           "detail": f"unit price {line['unit_price_minor']} against PO {pl['unit_price_minor']} ({variance_bp / 100:.2f}%)"})
        lines.append(row)
    expected_tax = (subtotal * po["tax_rate_bp"] + 5000) // 10000
    out.update({"subtotal_minor": subtotal, "invoice_tax_minor": inv["tax_minor"], "expected_tax_minor": expected_tax,
                "invoice_total_minor": inv["total_minor"], "tax_rate_bp": po["tax_rate_bp"]})
    if subtotal != inv["subtotal_minor"] or inv["subtotal_minor"] + inv["tax_minor"] != inv["total_minor"]:
        issues.append({"kind": "arithmetic_error", "detail": f"lines add to {subtotal}, subtotal {inv['subtotal_minor']} plus tax {inv['tax_minor']} is not the total {inv['total_minor']}"})
    if abs(inv["tax_minor"] - expected_tax) > tax_tol:
        issues.append({"kind": "tax_mismatch", "amount_minor": inv["tax_minor"] - expected_tax, "detail": f"tax {inv['tax_minor']}, expected {expected_tax} at {po['tax_rate_bp'] / 100:.2f}% rounded half-up"})
    small = any(r.get("price_variance_bp") for r in lines) or inv["tax_minor"] != expected_tax
    out["result"] = ("currency_mismatch" if any(i["kind"] == "currency_mismatch" for i in issues)
                     else "discrepancy" if issues else "within_tolerance" if small else "matched")
    return out


def _approver(db, amount_minor, currency, submitter):
    """The approver the authority matrix requires: the lowest tier whose limit covers the amount in
    the invoice's currency, moved up one tier when that approver is the person submitting."""
    tiers = db.query("SELECT * FROM approval_thresholds WHERE currency = ? ORDER BY tier", [currency])
    if not tiers:
        raise ToolError(f"No approval thresholds are configured for {currency}.", category="policy_blocked")
    for i, t in enumerate(tiers):
        if t["max_minor"] is None or amount_minor <= t["max_minor"]:
            chosen = t
            if t["approver_user_id"] == submitter:
                chosen = tiers[min(i + 1, len(tiers) - 1)]
            return chosen, tiers
    return tiers[-1], tiers


def _actor_id(db):
    row = db.one("SELECT user_id FROM session_caller WHERE id = 'default'")
    return row["user_id"] if row else None


def _replay(db, request_key, tool, payload):
    """A retry with the same request_key replays the first result (workbook C07); the key on another
    request is a conflict. Keys belong to the person signed in: another person's key never replays
    their result."""
    if not request_key or not isinstance(request_key, str):
        raise ToolError("request_key is required for every change.", category="invalid_input")
    row = db.one("SELECT * FROM ap_request_ledger WHERE actor_id = ? AND request_key = ?", [_actor_id(db), request_key])
    if row is None:
        return None
    if row["tool"] != tool or row["payload"] != payload:
        raise ToolError(f"request_key {request_key!r} was already used for a different request; use a new key for a new request.", category="conflict")
    result = row["result"] if isinstance(row["result"], dict) else json.loads(row["result"])
    result["idempotent_replay"] = True
    return result


def _remember(db, request_key, tool, payload, result):
    db.execute("INSERT INTO ap_request_ledger (actor_id, request_key, tool, payload, result, created_at) VALUES (?, ?, ?, ?, ?, ?)",
               [_actor_id(db), request_key, tool, payload, json.dumps(result, sort_keys=True), _now(db)])
    return result


def _next_id(db, table, column, prefix, start):
    count = db.one(f"SELECT COUNT(*) AS c FROM {table}")["c"]
    n = start + count
    while db.one(f"SELECT 1 FROM {table} WHERE {column} = ?", [f"{prefix}{n}"]):
        n += 1
    return f"{prefix}{n}"
