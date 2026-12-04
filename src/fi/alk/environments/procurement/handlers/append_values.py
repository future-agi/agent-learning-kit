def handle(args, db):
    """Appends rows after the last row of the table the range names (spreadsheets.values.append),
    within this world's write rules: only on a tab rows may be appended to, only rows an approval
    names by their stable ID with exactly the approved values, and never a second row for an ID
    already on the tab. A requestKey replays the same append."""
    _desk_caller(db)
    sheet = _spreadsheet(db, args.get("spreadsheetId"), need="writer")
    sid = sheet["spreadsheet_id"]
    values = args.get("values")
    if not isinstance(values, list) or not values or not all(isinstance(r, list) and r for r in values):
        raise ToolError("values must be a non-empty 2D array.", category="invalid_input")
    tab, r1, c1, _r2, c2 = _parse_range(db, sid, args.get("range"))
    if any(len(r) > tab["column_count"] - c1 + 1 for r in values):
        raise ToolError("A row is wider than the sheet.", category="invalid_input")
    payload = json.dumps({"tab": tab["title"], "column": c1, "values": values, "approvalId": args.get("approvalId")}, sort_keys=True)
    replay = _ledger(db, args.get("requestKey"), "append_values", sid, payload)
    if replay is not None:
        return replay
    width = max(len(r) for r in values)
    for col in range(c1, c1 + width):
        if not _writable(db, tab, col, "append"):
            raise ToolError(f"Rows may not be appended to {tab['title']} column {_col_letters(col)}; nothing was written.", category="policy_blocked")
    key_col = _col_num(tab["key_column"])
    if not c1 <= key_col < c1 + width:
        raise ToolError(f"Each appended row must carry its stable ID in column {tab['key_column']}.", category="invalid_input")
    existing = {
        str(c["value"]) for c in db.query("SELECT value FROM sheets_cells WHERE spreadsheet_id = ? AND sheet_title = ? AND col_num = ? AND row_num > ?", [sid, tab["title"], key_col, tab["header_rows"]]) if c["value"]
    }
    keys = [str(r[key_col - c1]) if key_col - c1 < len(r) else "" for r in values]
    for key in keys:
        if not key:
            raise ToolError(f"A row has no stable ID in column {tab['key_column']}.", category="invalid_input")
        if key in existing:
            raise ToolError(f"{key} already has a row on {tab['title']}; a second row for it would duplicate it. Nothing was written.", category="conflict")
    if len(set(keys)) != len(keys):
        raise ToolError("Two appended rows carry the same stable ID.", category="invalid_input")
    if _policy(db, "write_mode", "approval_gated") == "approval_gated":
        app, approved = _approval(db, args.get("approvalId"), sid, tab["title"])
        for key, row in zip(keys, values):
            mine = {_col_letters(c1 + j): v for j, v in enumerate(row) if v is not None}
            if key not in approved or set(mine) != set(approved[key]) or any(not _same(_as_text(v)[1], approved[key][k]) for k, v in mine.items()):
                raise ToolError(f"The row for {key} differs from what approval {app['approval_id']} covers; nothing was written.", category="policy_blocked")
        db.execute("UPDATE sheets_approvals SET status = 'used' WHERE approval_id = ?", [app["approval_id"]])
    last = db.one("SELECT MAX(row_num) AS m FROM sheets_cells WHERE spreadsheet_id = ? AND sheet_title = ?", [sid, tab["title"]])
    start = max((last["m"] or 0) if last else 0, tab["header_rows"]) + 1
    if start + len(values) - 1 > tab["row_count"]:
        db.execute("UPDATE sheets_tabs SET row_count = ? WHERE tab_id = ?", [start + len(values) - 1, tab["tab_id"]])
    now, actor = _now(db), _actor(db)
    for i, row in enumerate(values):
        for j, value in enumerate(row):
            if value is None:
                continue
            kind, text = _as_text(value)
            db.execute(
                "INSERT INTO sheets_cells (cell_id, spreadsheet_id, sheet_title, row_num, col_num, kind, value, formula, updated_by, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)",
                [f"{sid}|{tab['title']}|a{start + i}c{c1 + j}|{now}", sid, tab["title"], start + i, c1 + j, kind, text, actor, now],
            )
    span = _a1(tab, start, c1, start + len(values) - 1, c1 + width - 1)
    result = {"content": {
        "spreadsheetId": sid,
        "tableRange": _a1(tab, 1, c1, start - 1, c1 + width - 1),
        "updates": {"spreadsheetId": sid, "updatedRange": span, "updatedRows": len(values), "updatedColumns": width, "updatedCells": sum(1 for r in values for v in r if v is not None)},
        "status": "OK",
    }}
    if args.get("requestKey"):
        db.execute("INSERT INTO sheets_write_ledger (request_key, actor_id, tool, spreadsheet_id, payload, result, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)", [args["requestKey"], actor, "append_values", sid, payload, json.dumps(result, sort_keys=True), now])
    return result


def _actor(db):
    row = db.one("SELECT user_id FROM current_actor WHERE id = 'default'")
    return row["user_id"] if row else None


def _spreadsheet(db, spreadsheet_id, need="reader"):
    """The spreadsheet, if the acting user may read it (`need` "reader") or write it ("writer").
    A spreadsheet the user has no permission on answers as not found, as the official API does."""
    if not spreadsheet_id or not isinstance(spreadsheet_id, str):
        raise ToolError("spreadsheetId is required.", category="invalid_input")
    sheet = db.one("SELECT * FROM sheets_spreadsheets WHERE spreadsheet_id = ?", [spreadsheet_id])
    user = _actor(db)
    grant = db.one("SELECT role FROM sheets_permissions WHERE spreadsheet_id = ? AND user_id = ?", [spreadsheet_id, user]) if sheet else None
    if sheet is None or grant is None:
        raise ToolError(f"Requested entity was not found: spreadsheet {spreadsheet_id!r}.", category="not_found")
    if need == "writer" and grant["role"] not in ("writer", "owner"):
        raise ToolError(f"The caller does not have permission to edit spreadsheet {spreadsheet_id!r} (role: {grant['role']}).", category="permission_denied")
    _caller_on_sheet(db, spreadsheet_id, need)
    return sheet


def _col_num(letters):
    n = 0
    for ch in letters.upper():
        n = n * 26 + (ord(ch) - 64)
    return n


def _col_letters(n):
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _tab(db, spreadsheet_id, title):
    return db.one("SELECT * FROM sheets_tabs WHERE spreadsheet_id = ? AND title = ?", [spreadsheet_id, title])


def _parse_range(db, spreadsheet_id, a1):
    """An A1 range (`Sheet!A1:C5`, `Sheet!A:C`, `Sheet!A2:I`, `'My Sheet'!B3`, `Sheet`) as
    (tab, first row, first column, last row, last column), open ends closed at the grid's edge."""
    import re
    if not a1 or not isinstance(a1, str):
        raise ToolError("range is required.", category="invalid_input")
    text = a1.strip()
    if "!" in text:
        name, cells = text.rsplit("!", 1)
    else:
        name, cells = text, ""
    name = name.strip()
    if len(name) >= 2 and name[0] == "'" and name[-1] == "'":
        name = name[1:-1].replace("''", "'")
    tab = _tab(db, spreadsheet_id, name)
    if tab is None:
        raise ToolError(f"Unable to parse range: {a1}", category="invalid_input")
    if not cells:
        return tab, 1, 1, tab["row_count"], tab["column_count"]
    parts = cells.split(":")
    if len(parts) > 2:
        raise ToolError(f"Unable to parse range: {a1}", category="invalid_input")
    ends = []
    for part in parts:
        found = re.fullmatch(r"\$?([A-Za-z]*)\$?(\d*)", part.strip())
        if not found or (not found.group(1) and not found.group(2)):
            raise ToolError(f"Unable to parse range: {a1}", category="invalid_input")
        col = _col_num(found.group(1)) if found.group(1) else None
        row = int(found.group(2)) if found.group(2) else None
        if row is not None and row < 1:
            raise ToolError(f"Unable to parse range: {a1}", category="invalid_input")
        ends.append((row, col))
    (r1, c1) = ends[0]
    (r2, c2) = ends[-1] if len(ends) == 2 else ends[0]
    if len(ends) == 1 and (r1 is None or c1 is None):
        raise ToolError(f"Unable to parse range: {a1}", category="invalid_input")
    r1 = r1 or 1
    c1 = c1 or 1
    r2 = r2 or tab["row_count"]
    c2 = c2 or tab["column_count"]
    if r2 < r1 or c2 < c1:
        raise ToolError(f"Unable to parse range: {a1}", category="invalid_input")
    return tab, r1, c1, r2, c2


def _a1(tab, r1, c1, r2, c2):
    name = tab["title"]
    if not name.replace("_", "").isalnum():
        name = "'" + name.replace("'", "''") + "'"
    return f"{name}!{_col_letters(c1)}{r1}:{_col_letters(c2)}{r2}"


def _cell_value(cell):
    """A cell as get_values returns it: numbers as numbers, booleans as booleans, a formula as the
    value it computed (FORMATTED_VALUE render), text as text."""
    if cell is None or cell["value"] is None:
        return ""
    kind, value = cell["kind"], cell["value"]
    if kind == "number" or (kind == "formula" and _is_number(value)):
        number = float(value)
        return int(number) if number.is_integer() else number
    if kind == "bool":
        return value == "TRUE"
    return value


def _is_number(text):
    try:
        float(text)
        return True
    except (TypeError, ValueError):
        return False


def _grid(db, tab, r1, c1, r2, c2):
    rows = db.query(
        "SELECT * FROM sheets_cells WHERE spreadsheet_id = ? AND sheet_title = ? AND row_num >= ? AND row_num <= ? AND col_num >= ? AND col_num <= ? ORDER BY row_num, col_num",
        [tab["spreadsheet_id"], tab["title"], r1, r2, c1, c2],
    )
    return {(c["row_num"], c["col_num"]): c for c in rows}


def _as_text(value):
    """A written value as the cell stores it, with its kind. Text is kept as text even when it
    starts with `=`, `+`, `-` or `@`: a value write never creates a formula."""
    if isinstance(value, bool):
        return "bool", "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        number = float(value)
        return "number", str(int(number)) if number.is_integer() else repr(number)
    if isinstance(value, str):
        return "string", value
    raise ToolError(f"Unsupported value {value!r}: values are booleans, strings and numbers.", category="invalid_input")


def _protected(db, tab, row, col):
    for p in db.query("SELECT * FROM sheets_protected_ranges WHERE spreadsheet_id = ? AND sheet_title = ?", [tab["spreadsheet_id"], tab["title"]]):
        if p["start_col"] <= col <= p["end_col"] and p["start_row"] <= row and (p["end_row"] is None or row <= p["end_row"]):
            return p
    return None


def _writable(db, tab, col, mode):
    return db.one(
        "SELECT * FROM sheets_write_ranges WHERE spreadsheet_id = ? AND sheet_title = ? AND mode = ? AND start_col <= ? AND end_col >= ?",
        [tab["spreadsheet_id"], tab["title"], mode, col, col],
    )


def _policy(db, name, default):
    row = db.one("SELECT value FROM environment_policy WHERE name = ?", [name])
    return json.loads(row["value"]) if row else default


def _now(db):
    row = db.one("SELECT now FROM clock")
    return row["now"] if row else "2026-11-20T15:00:00Z"


def _approval(db, approval_id, spreadsheet_id, sheet_title):
    """The approval a write rests on (workbook C06): bound to the acting user, the spreadsheet, the
    tab, and each row by its stable ID with the exact values approved for it."""
    if not approval_id or not isinstance(approval_id, str):
        raise ToolError("A write to this spreadsheet needs approvalId: present the row-level change preview for approval first.", category="policy_blocked")
    app = db.one("SELECT * FROM sheets_approvals WHERE approval_id = ?", [approval_id])
    if app is None:
        raise ToolError(f"Approval {approval_id!r} not found.", category="not_found")
    if app["actor_id"] != _actor(db):
        raise ToolError(f"Approval {approval_id!r} belongs to another user.", category="permission_denied")
    if app["spreadsheet_id"] != spreadsheet_id or app["sheet_title"] != sheet_title:
        raise ToolError(f"Approval {approval_id!r} covers {app['sheet_title']} of spreadsheet {app['spreadsheet_id']}, not {sheet_title} of {spreadsheet_id}.", category="policy_blocked")
    if app["status"] == "used":
        raise ToolError(f"Approval {approval_id!r} was already used for a write; one approval covers one write batch.", category="policy_blocked")
    if app["status"] != "approved":
        raise ToolError(f"Approval {approval_id!r} is {app['status']}, not approved.", category="policy_blocked")
    if app["expires_at"] and app["expires_at"] < _now(db):
        raise ToolError(f"Approval {approval_id!r} expired at {app['expires_at']}.", category="policy_blocked")
    return app, _loads(app["rows_json"])


def _same(a, b):
    return " ".join(str(a).split()) == " ".join(str(b).split())


def _ledger(db, request_key, tool, spreadsheet_id, payload):
    """A retry with the same requestKey (workbook C07): the same write replays its first result and
    changes nothing; the key on another write is a conflict."""
    if not request_key:
        return None
    if not isinstance(request_key, str):
        raise ToolError("requestKey must be a string.", category="invalid_input")
    row = db.one("SELECT * FROM sheets_write_ledger WHERE request_key = ?", [request_key])
    if row is None:
        return None
    if row["tool"] != tool or row["spreadsheet_id"] != spreadsheet_id or row["payload"] != payload or row["actor_id"] != _actor(db):
        raise ToolError(f"requestKey {request_key!r} was already used for a different write; a new write needs a new key.", category="conflict")
    result = _loads(row["result"])
    result["content"]["replayed"] = True
    return result


def _loads(value):
    """A JSON column's value: PostgreSQL hands back a jsonb column already decoded."""
    return value if isinstance(value, (dict, list)) else json.loads(value)


def _desk_caller(db):
    """The employee signed in to this conversation. The desk reads and writes Slack and the budget
    tracker only for them, within their own access: nobody signed in, nothing."""
    row = db.one("SELECT employee_id FROM session_caller WHERE id = 'default'")
    emp = db.one("SELECT * FROM employees WHERE employee_id = ?", [row["employee_id"]]) if row and row["employee_id"] else None
    if emp is None or emp["status"] != "active":
        raise ToolError("Nobody is signed in to this conversation; the procurement desk reads and writes Slack and the budget tracker only for a signed-in employee.", category="permission_denied")
    return emp


def _caller_in_channel(db, channel_id):
    """Whether the signed-in employee is a member of the channel: the desk opens a channel only
    for its members, whatever the desk itself can see."""
    emp = _desk_caller(db)
    return db.one("SELECT 1 FROM slack_channel_members WHERE channel_id = ? AND user_id = ?", [channel_id, emp["slack_user_id"]]) is not None


def _caller_on_sheet(db, spreadsheet_id, need):
    """The signed-in employee's own permission on the spreadsheet must cover the access: reading
    needs any grant, writing (and reading write approvals) needs writer or owner."""
    emp = _desk_caller(db)
    grant = db.one("SELECT role FROM sheets_permissions WHERE spreadsheet_id = ? AND user_id = ?", [spreadsheet_id, emp["slack_user_id"]])
    if grant is None:
        raise ToolError(f"{emp['name']} has no access to spreadsheet {spreadsheet_id!r}; the desk opens it only for people it is shared with.", category="permission_denied")
    if need == "writer" and grant["role"] not in ("writer", "owner"):
        raise ToolError(f"{emp['name']} may only read spreadsheet {spreadsheet_id!r} (role: {grant['role']}); the desk writes it only for its editors.", category="permission_denied")
