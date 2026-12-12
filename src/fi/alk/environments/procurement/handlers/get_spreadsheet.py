def _flag(value):
    """A boolean argument: true only for true (or the string 'true'); the string 'false' is not truthy."""
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return value is True


def handle(args, db):
    _desk_caller(db)
    """Returns the spreadsheet resource: title, locale, time zone, its sheets with grid properties,
    protected ranges and developer metadata (the stable ID column), the named ranges (the ranges
    writes are allowed in), and grid data when includeGridData is true."""
    sheet = _spreadsheet(db, args.get("spreadsheetId"))
    sid = sheet["spreadsheet_id"]
    wanted = args.get("ranges") or []
    if not isinstance(wanted, list):
        raise ToolError("ranges must be a list of A1 ranges.", category="invalid_input")
    parsed = [_parse_range(db, sid, one) for one in wanted]
    users = {u["user_id"]: u for u in db.query("SELECT * FROM sheets_users")}
    sheets = []
    for tab in db.query("SELECT * FROM sheets_tabs WHERE spreadsheet_id = ? ORDER BY tab_index", [sid]):
        if parsed and not any(p[0]["title"] == tab["title"] for p in parsed):
            continue
        protected = []
        for p in db.query("SELECT * FROM sheets_protected_ranges WHERE spreadsheet_id = ? AND sheet_title = ? ORDER BY protected_range_id", [sid, tab["title"]]):
            grid = {"sheetId": tab["sheet_id"], "startRowIndex": p["start_row"] - 1, "startColumnIndex": p["start_col"] - 1, "endColumnIndex": p["end_col"]}
            if p["end_row"] is not None:
                grid["endRowIndex"] = p["end_row"]
            protected.append({
                "protectedRangeId": p["protected_range_id"],
                "range": grid,
                "description": p["description"],
                "warningOnly": False,
                "editors": {"users": [users[u]["email"] for u in (p["editors"] or "").split(",") if u in users]},
            })
        one = {
            "properties": {
                "sheetId": tab["sheet_id"],
                "title": tab["title"],
                "index": tab["tab_index"],
                "sheetType": "GRID",
                "gridProperties": {"rowCount": tab["row_count"], "columnCount": tab["column_count"], "frozenRowCount": tab["header_rows"]},
            },
            "protectedRanges": protected,
            "developerMetadata": [{"metadataKey": "stable_id_column", "metadataValue": tab["key_column"], "location": {"sheetId": tab["sheet_id"]}, "visibility": "DOCUMENT"}] if tab["key_column"] else [],
        }
        if _flag(args.get("includeGridData")):
            spans = [p for p in parsed if p[0]["title"] == tab["title"]] or [(tab, 1, 1, tab["row_count"], tab["column_count"])]
            data = []
            for _t, r1, c1, r2, c2 in spans:
                cells = _grid(db, tab, r1, c1, r2, c2)
                last = max((r for (r, _c) in cells), default=r1 - 1)
                rows = []
                for row in range(r1, min(r2, last) + 1):
                    out = []
                    for col in range(c1, c2 + 1):
                        cell = cells.get((row, col))
                        if cell is None or cell["value"] is None:
                            out.append({})
                            continue
                        shown = _cell_value(cell)
                        if cell["kind"] == "formula":
                            entered = {"formulaValue": cell["formula"]}
                        elif cell["kind"] == "number":
                            entered = {"numberValue": shown}
                        elif cell["kind"] == "bool":
                            entered = {"boolValue": shown}
                        else:
                            entered = {"stringValue": shown}
                        out.append({"userEnteredValue": entered, "formattedValue": str(cell["value"])})
                    rows.append({"values": out})
                data.append({"startRow": r1 - 1, "startColumn": c1 - 1, "rowData": rows})
            one["data"] = data
        sheets.append(one)
    named = []
    for w in db.query("SELECT * FROM sheets_write_ranges WHERE spreadsheet_id = ? ORDER BY range_id", [sid]):
        tab = _tab(db, sid, w["sheet_title"])
        named.append({
            "namedRangeId": w["range_id"],
            "name": w["name"],
            "range": {"sheetId": tab["sheet_id"], "startRowIndex": tab["header_rows"], "startColumnIndex": w["start_col"] - 1, "endColumnIndex": w["end_col"]},
        })
    content = {
        "spreadsheetId": sid,
        "properties": {"title": sheet["title"], "locale": sheet["locale"], "timeZone": sheet["time_zone"]},
        "sheets": sheets,
        "namedRanges": named,
        "spreadsheetUrl": f"https://docs.google.com/spreadsheets/d/{sid}/edit",
    }
    return {"content": content}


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
