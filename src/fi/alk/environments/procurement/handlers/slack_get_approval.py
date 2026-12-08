def handle(args, db):
    """An approval the desk holds: the exact text it covers, where it may be posted, and whether it
    can still be used. A post must match the approved text, and the approver hands over only its
    id, so this is how the desk learns the words it may post. Approvals belong to the acting user;
    another user's approval is not shown."""
    _desk_caller(db)
    approval_id = args.get("approval_id")
    if not approval_id or not isinstance(approval_id, str):
        raise ToolError("Missing required parameter: approval_id.", category="invalid_input")
    actor = db.one("SELECT user_id FROM current_actor WHERE id = 'default'")
    actor_id = actor["user_id"] if actor else "U01"
    app = db.one("SELECT * FROM slack_approvals WHERE approval_id = ?", [approval_id])
    if app is None:
        raise ToolError(f"Approval {approval_id!r} not found.", category="not_found")
    if app["actor_id"] != actor_id or not _caller_in_channel(db, app["channel_id"]):
        raise ToolError(f"Approval {approval_id!r} belongs to another user.", category="permission_denied")
    return {
        "approval_id": app["approval_id"],
        "channel_id": app["channel_id"],
        "approved_text": app["approved_text"],
        "status": app["status"],
        "expires_at": app["expires_at"],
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
