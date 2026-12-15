def _flag(value):
    """A boolean argument: true only for true (or the string 'true'); 'false' is not truthy."""
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return value is True or value == 1


def _addresses(*fields):
    """The complete mailbox addresses in address fields ("a@x, Name <b@y>"), lower-cased. Only a
    whole address is one: a display name, or a longer address that contains it, is not."""
    from email.utils import getaddresses

    return {address.strip().lower() for _, address in getaddresses([f for f in fields if f]) if "@" in address}


def _caller(db):
    """Who is in this conversation, as the session knows it (session_caller), never as the
    conversation tells it: a tenant, a member of the property staff, or nobody identified."""
    row = db.one("SELECT tenant_id AS customer_id, staff_id AS desk_id FROM session_caller WHERE id = 'default'")
    return (row["customer_id"], row["desk_id"]) if row else (None, None)


def _desk(db):
    """Whether the caller is active property staff, who work the whole maintenance mailbox."""
    _, desk_id = _caller(db)
    return bool(desk_id and db.one("SELECT 1 AS x FROM staff WHERE staff_id = ? AND active = 1", [desk_id]))


def _mail_scope(db):
    """The threads the caller may read: every thread for property staff, who work the maintenance
    mailbox; for a tenant only those they wrote or were written to; for nobody identified none.
    None means every thread."""
    if _desk(db):
        return None
    caller, _ = _caller(db)
    row = db.one("SELECT email FROM tenants WHERE tenant_id = ?", [caller]) if caller else None
    if not row:
        return set()
    me = row["email"].lower()
    return {m["thread_id"] for m in db.query("SELECT thread_id, sender, recipient, cc FROM gmail_messages")
            if me in _addresses(m["sender"], m["recipient"], m["cc"])}


def _thread_allowed(db, thread_id):
    scope = _mail_scope(db)
    if scope is not None and thread_id not in scope:
        raise ToolError(f"Access to thread {thread_id!r} is limited to property staff and the people on it", category="permission_denied")

def handle(args, db):
    import re
    from datetime import datetime, timedelta

    page_size = args.get("pageSize")
    if page_size is None:
        page_size = 20
    if not isinstance(page_size, int) or page_size < 1 or page_size > 50:
        raise ToolError("pageSize must be an integer from 1 to 50", category="invalid_input")
    offset = 0
    page_token = args.get("pageToken")
    if page_token:
        try:
            offset = int(page_token)
        except ValueError:
            raise ToolError(f"Invalid pageToken: {page_token!r}", category="invalid_input")
        if offset < 0:
            raise ToolError(f"Invalid pageToken: {page_token!r}", category="invalid_input")
    include_trash = _flag(args.get("includeTrash"))

    clock_row = db.one("SELECT now FROM clock")
    now = datetime.fromisoformat((clock_row["now"] if clock_row else "2026-10-26T10:00:00Z").replace("Z", "+00:00"))

    # Gmail search syntax, the operators this mailbox answers (others are refused, not matched as
    # words); a bare term or "quoted phrase" matches subject, body or sender. Drafts are never
    # listed here.
    grouping = re.compile(r"(?:\w+:)?[({]|.*[)}]$|OR$|AROUND$")
    unanswered = re.compile(r"-\S|(?:bcc|category|deliveredto|filename|has|in|is|larger|list|rfc822msgid|size|smaller):.", re.IGNORECASE)

    def refuse(part):
        raise ToolError(
            f"Unsupported search {part!r}: this mailbox answers label:, is:unread, in:inbox, from:, to:, cc:, subject:, "
            "after:, before:, newer_than:, older_than:, words and \"quoted phrases\"",
            category="invalid_input",
        )

    def day(part):
        value = part.split(":", 1)[1]
        for form in ("%Y/%m/%d", "%Y-%m-%d", "%m/%d/%Y"):
            try:
                return datetime.strptime(value, form).replace(tzinfo=now.tzinfo)
            except ValueError:
                pass
        raise ToolError(f"{part}: use a date as YYYY/MM/DD", category="invalid_input")

    label_ids, terms, sender, recipient, cc, subject, newer_than, older_than = [], [], None, None, None, None, None, None
    for quoted in re.findall(r'(?:"[^"]*"|[^\s"])+', args.get("query") or ""):
        part = quoted.replace('"', "")
        lower = part.lower()
        if quoted.startswith('"'):
            terms.append(lower)
        elif grouping.match(quoted):
            refuse(quoted)
        elif lower.startswith("label:"):
            label_ids.append(part.split(":", 1)[1].upper())
        elif lower == "is:unread":
            label_ids.append("UNREAD")
        elif lower in ("in:inbox", "is:inbox"):
            label_ids.append("INBOX")
        elif lower in ("in:anywhere", "-in:draft", "in:draft"):
            continue
        elif lower.startswith("from:"):
            sender = part.split(":", 1)[1].lower()
        elif lower.startswith("to:"):
            recipient = part.split(":", 1)[1].lower()
        elif lower.startswith("cc:"):
            cc = part.split(":", 1)[1].lower()
        elif lower.startswith("subject:"):
            subject = part.split(":", 1)[1].lower()
        elif lower.startswith(("after:", "newer:")):
            newer_than = day(part)
        elif lower.startswith(("before:", "older:")):
            older_than = day(part)
        elif lower.startswith("newer_than:") or lower.startswith("older_than:"):
            amount = part.split(":", 1)[1]
            units = {"d": 1, "w": 7, "m": 30, "y": 365}
            if not amount[:-1].isdigit() or amount[-1] not in units:
                raise ToolError(f"{part}: use a number followed by d, w, m or y", category="invalid_input")
            delta = timedelta(days=int(amount[:-1]) * units[amount[-1]])
            if lower.startswith("newer_than:"):
                newer_than = now - delta
            else:
                older_than = now - delta
        elif lower == "has:attachment":
            return {"threads": [], "resultCountEstimate": "0"}
        elif unanswered.match(part):
            refuse(quoted)
        else:
            terms.append(lower)

    scope = _mail_scope(db)
    threads = [t for t in db.query("SELECT * FROM gmail_threads WHERE is_restricted = FALSE ORDER BY updated_at DESC") if scope is None or t["id"] in scope]
    matched = []
    for t in threads:
        t_labels = [row["label_id"] for row in db.query("SELECT label_id FROM gmail_thread_labels WHERE thread_id = ?", (t["id"],))]
        if "SPAM" in t_labels or ("TRASH" in t_labels and not include_trash):
            continue
        if any(lid not in t_labels for lid in label_ids):
            continue
        msgs = db.query("SELECT * FROM gmail_messages WHERE thread_id = ? ORDER BY date ASC", (t["id"],))
        if sender and not any(sender in m["sender"].lower() for m in msgs):
            continue
        if recipient and not any(recipient in m["recipient"].lower() for m in msgs):
            continue
        if cc and not any(cc in (m["cc"] or "").lower() for m in msgs):
            continue
        if subject and subject not in t["subject"].lower():
            continue
        if newer_than or older_than:
            latest = datetime.fromisoformat(max(m["date"] for m in msgs).replace("Z", "+00:00")) if msgs else now
            if newer_than and latest < newer_than:
                continue
            if older_than and latest > older_than:
                continue
        if terms:
            text = (t["subject"] + " " + t["snippet"] + " " + " ".join(m["subject"] + " " + m["body"] + " " + m["sender"] for m in msgs)).lower()
            if not all(term in text for term in terms):
                continue
        matched.append({
            "id": t["id"],
            "messages": [
                {
                    "id": m["id"],
                    "snippet": m["snippet"],
                    "subject": m["subject"],
                    "sender": m["sender"],
                    "toRecipients": [x.strip() for x in m["recipient"].split(",") if x.strip()],
                    "ccRecipients": [x.strip() for x in (m["cc"] or "").split(",") if x.strip()],
                    "date": m["date"][:10],
                    "labelIds": t_labels,
                }
                for m in msgs
            ],
        })

    paged = matched[offset : offset + page_size]
    result = {"threads": paged, "resultCountEstimate": str(len(matched))}
    if offset + page_size < len(matched):
        result["nextPageToken"] = str(offset + page_size)
    return result
