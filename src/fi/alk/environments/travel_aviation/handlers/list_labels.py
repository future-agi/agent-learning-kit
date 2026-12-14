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
    page_size = args.get("pageSize")
    if page_size is not None and (not isinstance(page_size, int) or page_size < 1):
        raise ToolError("pageSize must be a positive integer", category="invalid_input")
    offset = 0
    if args.get("pageToken"):
        try:
            offset = int(args["pageToken"])
        except ValueError:
            raise ToolError(f"Invalid pageToken: {args['pageToken']!r}", category="invalid_input")

    # User-defined labels only; the system label IDs (INBOX, UNREAD, STARRED, IMPORTANT, SENT,
    # DRAFT, SPAM, TRASH, CHAT) are known without listing them.
    labels = []
    for label in db.query("SELECT * FROM gmail_labels WHERE type = 'user' ORDER BY name ASC"):
        threads = [row["thread_id"] for row in db.query("SELECT thread_id FROM gmail_thread_labels WHERE label_id = ?", (label["id"],))]
        unread = [
            thread for thread in threads
            if db.one("SELECT 1 FROM gmail_thread_labels WHERE thread_id = ? AND label_id = 'UNREAD'", (thread,))
        ]
        labels.append({"labelId": label["id"], "name": label["name"], "threadsTotal": len(threads), "threadsUnread": len(unread)})

    paged = labels[offset : offset + page_size] if page_size else labels[offset:]
    result = {"labels": paged}
    if page_size and offset + page_size < len(labels):
        result["nextPageToken"] = str(offset + page_size)
    return result
