def handle(args, db):
    _desk_caller(db)
    channel_id = args.get("channel_id")
    message_ts = args.get("message_ts")
    if not channel_id or not isinstance(channel_id, str):
        raise ToolError("Missing required parameter: channel_id.", category="invalid_input")
    if not message_ts or not isinstance(message_ts, str) or "." not in message_ts:
        raise ToolError("message_ts must be the parent message's ts, a string with a decimal point.", category="invalid_input")
    limit = args.get("limit") if args.get("limit") is not None else 100
    if not isinstance(limit, int) or limit < 1 or limit > 1000:
        raise ToolError("limit must be an integer from 1 to 1000.", category="invalid_input")
    offset = 0
    if args.get("cursor"):
        try:
            offset = int(args["cursor"])
        except ValueError:
            raise ToolError(f"Invalid cursor: {args['cursor']!r}.", category="invalid_input")

    actor = db.one("SELECT user_id FROM current_actor WHERE id = 'default'")
    actor_id = actor["user_id"] if actor else "U01"
    channel = db.one("SELECT * FROM slack_channels WHERE channel_id = ?", [channel_id])
    if channel is None:
        raise ToolError(f"channel_not_found: {channel_id!r}.", category="not_found")
    if not _caller_in_channel(db, channel_id):
        raise ToolError(f"Access denied: the person signed in is not a member of channel {channel_id!r}; the desk reads and posts there only for its members.", category="permission_denied")
    member = db.one("SELECT 1 FROM slack_channel_members WHERE channel_id = ? AND user_id = ?", [channel_id, actor_id])
    if channel["is_private"] and member is None:
        raise ToolError(f"Access denied: you are not a member of private channel {channel_id!r}.", category="permission_denied")

    parent = db.one("SELECT * FROM slack_messages WHERE channel_id = ? AND (ts = ? OR thread_ts = ?)", [channel_id, message_ts, message_ts])
    if parent is None:
        raise ToolError(f"thread_not_found: no thread {message_ts!r} in channel {channel_id!r}.", category="not_found")

    sql = "SELECT message_id, channel_id, user_id, text, ts, thread_ts, permalink FROM slack_messages WHERE channel_id = ? AND (thread_ts = ? OR ts = ?)"
    params = [channel_id, message_ts, message_ts]
    if args.get("oldest"):
        sql += " AND ts >= ?"
        params.append(str(args["oldest"]))
    if args.get("latest"):
        sql += " AND ts <= ?"
        params.append(str(args["latest"]))
    sql += " ORDER BY ts ASC LIMIT ? OFFSET ?"
    params.extend([limit + 1, offset])
    rows = db.query(sql, params)
    has_more = len(rows) > limit
    page = rows[:limit]
    result = {
        "channel_id": channel_id,
        "message_ts": message_ts,
        "messages": [
            {
                "message_id": m["message_id"],
                "user_id": m["user_id"],
                "text": m["text"],
                "ts": m["ts"],
                "thread_ts": m["thread_ts"],
                "permalink": m["permalink"],
            }
            for m in page
        ],
        "has_more": has_more,
    }
    if has_more:
        result["next_cursor"] = str(offset + limit)
    return result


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
