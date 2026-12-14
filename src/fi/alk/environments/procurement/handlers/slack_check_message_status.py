def handle(args, db):
    _desk_caller(db)
    if "request_key" not in args or not args["request_key"]:
        raise ToolError("Missing required parameter: request_key.")
        
    request_key = args["request_key"]
    row = db.one("SELECT * FROM slack_message_ledger WHERE request_key = ?", [request_key])
    if row is None:
        raise ToolError(f"Request key {request_key!r} not found in message ledger.")
        
    if not _caller_in_channel(db, row["channel_id"]):
        raise ToolError(f"Request key {request_key!r} not found in message ledger.", category="not_found")
    msg = db.one("SELECT permalink FROM slack_messages WHERE message_id = ?", [row["message_id"]])
    permalink = msg["permalink"] if msg else f"https://slack.example.com/archives/{row['channel_id']}/{row['message_id']}"
    
    return {
        "channel_id": row["channel_id"],
        "created_at": row["created_at"],
        "message_id": row["message_id"],
        "permalink": permalink,
        "request_key": row["request_key"],
        "status": row["status"],
        "text": row["text"],
        "thread_ts": row["thread_ts"]
    }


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
