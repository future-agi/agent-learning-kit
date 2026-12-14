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
    message_id = (args.get("messageId") or "").strip() if isinstance(args.get("messageId"), str) else ""
    if not message_id:
        raise ToolError("messageId is required", category="invalid_input")
    message_format = args.get("messageFormat") or "FULL_CONTENT"
    if message_format not in ("MESSAGE_FORMAT_UNSPECIFIED", "MINIMAL", "FULL_CONTENT", "METADATA_ONLY"):
        raise ToolError(f"Unknown messageFormat {message_format!r}", category="invalid_input")

    m = db.one("SELECT * FROM gmail_messages WHERE id = ?", (message_id,))
    if m is None:
        raise ToolError(f"Message {message_id!r} not found", category="not_found")
    t = db.one("SELECT is_restricted FROM gmail_threads WHERE id = ?", (m["thread_id"],))
    if not _visible(db, m["thread_id"]):
        raise ToolError(f"Message {message_id!r} is another person's; it is opened only with them in the conversation", category="permission_denied")
    if t and t["is_restricted"]:
        raise ToolError(f"Access to message {message_id!r} is restricted by mailbox ACL", category="permission_denied")

    labels = [row["label_id"] for row in db.query("SELECT label_id FROM gmail_thread_labels WHERE thread_id = ?", (m["thread_id"],))]
    message = {
        "id": m["id"],
        "snippet": m["snippet"],
        "subject": m["subject"],
        "sender": m["sender"],
        "toRecipients": [x.strip() for x in m["recipient"].split(",") if x.strip()],
        "ccRecipients": [x.strip() for x in (m["cc"] or "").split(",") if x.strip()],
        "date": m["date"][:10],
        "attachmentIds": [],
        "attachments": [],
        "labelIds": labels,
    }
    if message_format in ("FULL_CONTENT", "MESSAGE_FORMAT_UNSPECIFIED"):
        message["plaintextBody"] = m["body"]
        message["htmlBody"] = ""
    return message
