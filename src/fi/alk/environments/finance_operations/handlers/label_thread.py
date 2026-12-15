def handle(args, db):
    _ap_desk_guard(db)
    thread_id = (args.get("threadId") or "").strip() if isinstance(args.get("threadId"), str) else ""
    if not thread_id:
        raise ToolError("threadId is required", category="invalid_input")
    label_ids = args.get("labelIds")
    if not isinstance(label_ids, list) or not label_ids or not all(isinstance(x, str) and x for x in label_ids):
        raise ToolError("labelIds must be a non-empty list of label IDs", category="invalid_input")

    t = db.one("SELECT * FROM gmail_threads WHERE id = ?", (thread_id,))
    if t is None:
        raise ToolError(f"Thread {thread_id!r} not found", category="not_found")
    if t["is_restricted"]:
        raise ToolError(f"Access to thread {thread_id!r} is restricted", category="permission_denied")

    for lid in label_ids:
        if lid in ("TRASH", "SPAM"):
            raise ToolError(f"Use apply_sensitive_thread_label to add {lid}; it is not available in this mailbox", category="invalid_input")
        if db.one("SELECT id FROM gmail_labels WHERE id = ?", (lid,)) is None:
            raise ToolError(f"Label {lid!r} does not exist; labelIds takes label IDs, not names", category="not_found")

    for lid in label_ids:
        if not db.one("SELECT 1 FROM gmail_thread_labels WHERE thread_id = ? AND label_id = ?", (thread_id, lid)):
            db.execute("INSERT INTO gmail_thread_labels (thread_id, label_id) VALUES (?, ?)", (thread_id, lid))
    return {}


def _ap_desk_guard(db):
    """The AP desk's mailbox, policy library and match register serve signed-in AP staff only."""
    row = db.one("SELECT user_id FROM session_caller WHERE id = 'default'")
    uid = row["user_id"] if row else None
    user = db.one("SELECT role, active FROM ap_users WHERE user_id = ?", [uid]) if uid else None
    if user is None or not user["active"] or user["role"] not in ("ap_clerk", "ap_lead", "controller", "cfo"):
        raise ToolError("The AP mailbox, policy library and match register serve signed-in AP staff only.", category="permission_denied")
