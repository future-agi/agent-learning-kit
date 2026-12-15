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
    page_size = args.get("pageSize")
    if page_size is None:
        page_size = 20
    if not isinstance(page_size, int) or page_size < 1 or page_size > 50:
        raise ToolError("pageSize must be an integer from 1 to 50", category="invalid_input")
    offset = 0
    if args.get("pageToken"):
        try:
            offset = int(args["pageToken"])
        except ValueError:
            raise ToolError(f"Invalid pageToken: {args['pageToken']!r}", category="invalid_input")
        if offset < 0:
            raise ToolError(f"Invalid pageToken: {args['pageToken']!r}", category="invalid_input")
    view = args.get("view") or "DRAFT_VIEW_FULL"
    if view not in ("DRAFT_VIEW_UNSPECIFIED", "DRAFT_VIEW_METADATA_ONLY", "DRAFT_VIEW_FULL"):
        raise ToolError(f"Unknown view {view!r}", category="invalid_input")
    terms, filters = [], []
    for part in (args.get("query") or "").split():
        operator, colon, value = part.partition(":")
        if not colon:
            terms.append(part.lower())
        elif operator.lower() in ("to", "cc", "bcc", "subject") and value:
            filters.append((operator.lower(), value.strip('"').lower()))
        else:
            raise ToolError(f"Unsupported draft search operator {part!r}; drafts support to:, cc:, bcc: and subject:", category="invalid_input")

    drafts = []
    for d in db.query("SELECT * FROM gmail_drafts ORDER BY updated_at DESC"):
        if not _visible(db, d["thread_id"]):
            continue
        text = f"{d['subject']} {d['body']} {d['recipient']}".lower()
        if terms and not all(term in text for term in terms):
            continue
        fields = {"to": d["recipient"], "cc": d["cc"] or "", "bcc": d["bcc"] or "", "subject": d["subject"]}
        if any(value not in fields[operator].lower() for operator, value in filters):
            continue
        draft = {
            "id": d["id"],
            "threadId": d["thread_id"],
            "toRecipients": [x.strip() for x in d["recipient"].split(",") if x.strip()],
            "ccRecipients": [x.strip() for x in (d["cc"] or "").split(",") if x.strip()],
            "bccRecipients": [x.strip() for x in (d["bcc"] or "").split(",") if x.strip()],
            "date": d["created_at"][:10],
            "humanEdited": bool(d["is_human_edited"]),
        }
        if view != "DRAFT_VIEW_METADATA_ONLY":
            draft["subject"] = d["subject"]
            draft["plaintextBody"] = d["body"]
            draft["htmlBody"] = ""
        drafts.append(draft)

    paged = drafts[offset : offset + page_size]
    result = {"drafts": paged}
    if offset + page_size < len(drafts):
        result["nextPageToken"] = str(offset + page_size)
    return result
