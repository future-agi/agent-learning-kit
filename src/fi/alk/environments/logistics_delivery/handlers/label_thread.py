_DESK_DOMAIN = "@swiftline-parcel.example"


def _addresses(*fields):
    """The complete mailbox addresses in address fields, lower-cased."""
    from email.utils import getaddresses

    return {address.strip().lower() for _, address in getaddresses([f for f in fields if f]) if "@" in address}


def _mail_caller(db):
    """The signed-in caller: ("recipient", email) or ("staff", staff_id); None when nobody is."""
    row = db.one("SELECT recipient_id, staff_id FROM session_caller WHERE id = 'default'")
    if row and row["recipient_id"]:
        r = db.one("SELECT email FROM recipients WHERE recipient_id = ?", (row["recipient_id"],))
        return ("recipient", r["email"].strip().lower() if r else None)
    if row and row["staff_id"]:
        return ("staff", row["staff_id"])
    return None


def _visible(db, thread_id):
    """The support mailbox holds every recipient's email. With a recipient in the conversation the
    desk opens only threads whose outside correspondents are that recipient; staff see the mailbox;
    nobody signed in sees nothing."""
    who = _mail_caller(db)
    if who is None:
        return False
    if who[0] == "staff":
        return True
    people = set()
    for m in db.query("SELECT sender, recipient, cc FROM gmail_messages WHERE thread_id = ?", (thread_id,)):
        people |= {a for a in _addresses(m["sender"], m["recipient"], m["cc"]) if not a.endswith(_DESK_DOMAIN)}
    for d in db.query("SELECT recipient, cc, bcc FROM gmail_drafts WHERE thread_id = ?", (thread_id,)):
        people |= {a for a in _addresses(d["recipient"], d["cc"], d["bcc"]) if not a.endswith(_DESK_DOMAIN)}
    return bool(people) and people <= {who[1]}


def handle(args, db):
    thread_id = (args.get("threadId") or "").strip() if isinstance(args.get("threadId"), str) else ""
    if not thread_id:
        raise ToolError("threadId is required", category="invalid_input")
    label_ids = args.get("labelIds")
    if not isinstance(label_ids, list) or not label_ids or not all(isinstance(x, str) and x for x in label_ids):
        raise ToolError("labelIds must be a non-empty list of label IDs", category="invalid_input")

    t = db.one("SELECT * FROM gmail_threads WHERE id = ?", (thread_id,))
    if t is None:
        raise ToolError(f"Thread {thread_id!r} not found", category="not_found")
    if not _visible(db, thread_id):
        raise ToolError(f"Thread {thread_id!r} is another person's", category="permission_denied")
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
