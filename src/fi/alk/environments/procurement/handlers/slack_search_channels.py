def handle(args, db):
    _desk_caller(db)
    keywords = args.get("keywords") or []
    if not isinstance(keywords, list) or not all(isinstance(k, str) for k in keywords):
        raise ToolError("keywords must be a list of words or quoted phrases", category="invalid_input")
    query = (args.get("natural_language_query") or "").strip()
    limit = args.get("limit") if args.get("limit") is not None else 20
    if not isinstance(limit, int) or limit < 1 or limit > 20:
        raise ToolError("limit must be an integer from 1 to 20", category="invalid_input")
    offset = 0
    if args.get("cursor"):
        try:
            offset = int(args["cursor"])
        except ValueError:
            raise ToolError(f"Invalid cursor: {args['cursor']!r}", category="invalid_input")
    types = [t.strip() for t in (args.get("channel_types") or "public_channel").split(",") if t.strip()]
    for t in types:
        if t not in ("public_channel", "private_channel"):
            raise ToolError(f"channel_types: {t!r} is not public_channel or private_channel", category="invalid_input")

    actor = db.one("SELECT user_id FROM current_actor WHERE id = 'default'")
    actor_id = actor["user_id"] if actor else "U01"
    terms = [k.strip('"').lower() for k in keywords if k.strip('"')]

    found = []
    for channel in db.query("SELECT * FROM slack_channels ORDER BY name ASC"):
        if not _caller_in_channel(db, channel["channel_id"]):
            continue
        member = db.one("SELECT 1 FROM slack_channel_members WHERE channel_id = ? AND user_id = ?", (channel["channel_id"], actor_id)) is not None
        private = bool(channel["is_private"])
        # A private channel is visible only to its members; the rest of the workspace cannot
        # learn it exists.
        if private and not member:
            continue
        if ("private_channel" if private else "public_channel") not in types:
            continue
        text = f"{channel['name']} {channel['topic']}".lower()
        if terms and not all(term in text for term in terms):
            continue
        if not terms and query and not any(word in text for word in query.lower().split()):
            continue
        count = db.one("SELECT COUNT(*) AS cnt FROM slack_channel_members WHERE channel_id = ?", (channel["channel_id"],))
        found.append({
            "channel_id": channel["channel_id"],
            "name": channel["name"],
            "topic": channel["topic"],
            "purpose": channel["topic"],
            "is_private": private,
            "is_member": member,
            "member_count": count["cnt"] if count else 0,
            "is_archived": False,
        })

    page = found[offset : offset + limit]
    result = {"channels": page}
    if offset + limit < len(found):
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
