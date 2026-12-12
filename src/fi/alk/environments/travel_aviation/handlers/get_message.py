_STORE = "@meridianair.example"


def _addresses(*fields):
    """The complete mailbox addresses in address fields ("a@x, Name <b@y>"), lower-cased. Only a
    whole address is one: a display name, or a longer address that contains it, is not."""
    from email.utils import getaddresses

    return {address.strip().lower() for _, address in getaddresses([f for f in fields if f]) if "@" in address}


def _caller_emails(db):
    """The addresses of the verified booking's passengers and contact, set by the session; None when nobody is verified."""
    row = db.one("SELECT record_locator FROM session_caller WHERE id = 'default' AND verified = 1")
    if row is None:
        return None
    loc = row["record_locator"]
    emails = {r["email"].lower() for r in db.query("SELECT p.email FROM booking_passengers bp JOIN passengers p ON p.passenger_id = bp.passenger_id WHERE bp.record_locator = ?", [loc])}
    lead = db.one("SELECT p.email FROM bookings b JOIN passengers p ON p.passenger_id = b.lead_passenger_id WHERE b.record_locator = ?", [loc])
    if lead:
        emails.add(lead["email"].lower())
    return emails


def _people(*fields):
    """The non-airline addresses in address fields."""
    return {address for address in _addresses(*fields) if not address.endswith(_STORE)}


def _yours(db, thread_id):
    """The care mailbox holds every passenger's email; the desk opens a thread only while the passengers on it
    are the verified booking's. A thread with no passenger on it is the airline's own and is not opened for a caller."""
    people = set()
    for m in db.query("SELECT sender, recipient, cc FROM gmail_messages WHERE thread_id = ?", (thread_id,)):
        people |= _people(m["sender"], m["recipient"], m["cc"])
    for d in db.query("SELECT recipient, cc, bcc FROM gmail_drafts WHERE thread_id = ?", (thread_id,)):
        people |= _people(d["recipient"], d["cc"], d["bcc"])
    mine = _caller_emails(db)
    return mine is not None and bool(people) and people <= mine


def _flag(value):
    """A boolean argument: true only for true (or the string 'true'); 'false' is not truthy."""
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return value is True or value == 1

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
    if t and t["is_restricted"]:
        raise ToolError(f"Access to message {message_id!r} is restricted by mailbox ACL", category="permission_denied")
    if not _yours(db, m["thread_id"]):
        thread_id = m["thread_id"]
        raise ToolError(f"Thread {thread_id!r} is another passenger's; it is opened only with that passenger, after verification", category="permission_denied")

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
