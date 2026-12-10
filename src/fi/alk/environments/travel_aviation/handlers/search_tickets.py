import json
import re


def _j(value):
    """A JSON column as a value: text on SQLite, already parsed on PostgreSQL."""
    if value is None or value == "":
        return None
    return json.loads(value) if isinstance(value, str) else value


def _now(db):
    row = db.one("SELECT now FROM clock")
    return row["now"] if row else "2026-11-20T15:00:00Z"


def _policy(db, name, default):
    row = db.one("SELECT value FROM environment_policy WHERE name = ?", [name])
    return _j(row["value"]) if row else default


def _flag(value):
    """A boolean argument: true only for true (or the string 'true'); 'false' is not truthy."""
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return value is True or value == 1


def _approved_tags(db):
    value = _policy(db, "approved_tags", "")
    return {x.strip() for x in (value if isinstance(value, list) else str(value).split(",")) if x and x.strip()}


def _int(value, name):
    if isinstance(value, bool):
        raise ToolError(f"{name} must be an integer ID", category="invalid_input")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("#").isdigit():
        return int(value.strip().lstrip("#"))
    raise ToolError(f"{name} must be an integer ID", category="invalid_input")


def _actor(db):
    row = db.one("SELECT user_id FROM current_actor WHERE id = 'default'")
    return int(row["user_id"]) if row else None


def _member_groups(db):
    return {r["group_id"] for r in db.query("SELECT group_id FROM zendesk_group_memberships WHERE user_id = ?", [_actor(db)])}


def _service(db):
    if not _policy(db, "zendesk_available", True):
        raise ToolError("Zendesk did not answer (503 from the Workato connection); nothing was read or changed. Retry later.", category="unavailable")


def _ticket_obj(db, t, include=""):
    out = {
        "id": t["id"], "url": f"https://meridian-support.zendesk.example/api/v2/tickets/{t['id']}.json", "subject": t["subject"],
        "description": t["description"], "status": t["status"], "priority": t["priority"], "type": t["type"],
        "requester_id": t["requester_id"], "submitter_id": t["requester_id"], "assignee_id": t["assignee_id"],
        "organization_id": t["organization_id"], "group_id": t["group_id"], "tags": _j(t["tags"]) or [],
        "custom_fields": [{"id": k, "value": v} for k, v in sorted((_j(t["custom_fields"]) or {}).items())],
        "ticket_form_id": t["ticket_form_id"], "brand_id": t["brand_id"], "external_id": t.get("external_id"), "created_at": t["created_at"], "updated_at": t["updated_at"],
    }
    if "slas" in (include or ""):
        out["slas"] = {"policy_metrics": [
            {"metric": s["metric"], "breach_at": s["breach_at"], "stage": s["stage"],
             "minutes": _minutes_left(db, s["breach_at"]) if s["stage"] == "active" else None}
            for s in db.query("SELECT * FROM zendesk_ticket_slas WHERE ticket_id = ? ORDER BY metric", [t["id"]])]}
    return out


def _minutes_left(db, breach_at):
    from datetime import datetime
    now = datetime.fromisoformat(_now(db).replace("Z", "+00:00"))
    return int((datetime.fromisoformat(breach_at.replace("Z", "+00:00")) - now).total_seconds() // 60)


def _visible(db, t):
    """A ticket this connection may see: never one in a restricted group the acting user is not in, and only
    what the caller rule allows."""
    if t is None:
        return False
    g = db.one("SELECT * FROM zendesk_groups WHERE id = ?", [t["group_id"]]) if t["group_id"] else None
    if g is not None and g["restricted"] and t["group_id"] not in _member_groups(db):
        return False
    return _may_see(db, t)


def _ticket(db, ticket_id):
    _service(db)
    tid = _int(ticket_id, "ticket_id")
    t = db.one("SELECT * FROM zendesk_tickets WHERE id = ?", [tid])
    if t is None:
        raise ToolError(f"Ticket {tid} not found", category="not_found")
    if not _visible(db, t):
        raise ToolError(f"You do not have access to ticket {tid}", category="permission_denied")
    return t


def _audit(db, ticket_id, field, previous, value, now):
    aid = 1 + max([r["id"] for r in db.query("SELECT id FROM zendesk_audits")] or [90000])
    db.execute("INSERT INTO zendesk_audits (id, ticket_id, field, previous, value, created_at, author_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
               [aid, ticket_id, field, previous, value, now, _actor(db)])


def _paged(items, args, key):
    page = args.get("page", 1)
    per = args.get("per_page", 25)
    if isinstance(page, bool) or not isinstance(page, int) or page < 1:
        raise ToolError("page must be an integer from 1", category="invalid_input")
    if isinstance(per, bool) or not isinstance(per, int) or not 1 <= per <= 100:
        raise ToolError("per_page must be an integer from 1 to 100", category="invalid_input")
    start = (page - 1) * per
    chunk = items[start:start + per]
    return {key: chunk, "count": len(items), "next_page": page + 1 if start + per < len(items) else None,
            "previous_page": page - 1 if page > 1 else None}


def _caller_emails(db):
    row = db.one("SELECT record_locator FROM session_caller WHERE id = 'default' AND verified = 1")
    if row is None:
        return None
    loc = row["record_locator"]
    emails = {r["email"].lower() for r in db.query("SELECT p.email FROM booking_passengers bp JOIN passengers p ON p.passenger_id = bp.passenger_id WHERE bp.record_locator = ?", [loc])}
    lead = db.one("SELECT p.email FROM bookings b JOIN passengers p ON p.passenger_id = b.lead_passenger_id WHERE b.record_locator = ?", [loc])
    if lead:
        emails.add(lead["email"].lower())
    return emails


def _may_see(db, t):
    """The disruption desk opens a ticket only while its requester is a passenger of the verified booking,
    matched by email address, never by name."""
    mine = _caller_emails(db)
    if mine is None:
        return False
    u = db.one("SELECT email FROM zendesk_users WHERE id = ?", [t["requester_id"]])
    return u is not None and u["email"].lower() in mine


def _may_change(db, t, change):
    if not _may_see(db, t):
        raise ToolError(f"Ticket {t['id']} is not this passenger's", category="permission_denied")


def _may_create(db, user):
    mine = _caller_emails(db)
    return mine is not None and user["email"].lower() in mine

ORDER = {"status": ("new", "open", "pending", "hold", "solved", "closed"), "priority": ("low", "normal", "high", "urgent")}
FIELDS = ("status", "priority", "requester", "organization", "group", "assignee", "tags", "type", "ticket_type")


def handle(args, db):
    _service(db)
    query = args.get("query")
    if not isinstance(query, str) or not query.strip():
        raise ToolError("query is required", category="invalid_input")
    sort_by = args.get("sort_by") or "updated_at"
    if sort_by not in ("updated_at", "created_at", "priority", "status", "ticket_type"):
        raise ToolError("sort_by must be updated_at, created_at, priority, status or ticket_type", category="invalid_input")
    order = args.get("sort_order") or "desc"
    if order not in ("asc", "desc"):
        raise ToolError("sort_order must be asc or desc", category="invalid_input")
    filters, words = [], []
    for part in re.findall(r'"[^"]*"|\S+', query):
        if part.startswith('"'):
            words.append(part.strip('"').lower())
            continue
        op = re.match(r"^(status|priority|created|updated)(<=|>=|<|>)(\S+)$", part, flags=re.I)
        if op:
            field, sign, value = op.group(1).lower(), op.group(2), op.group(3).lower()
            if field == "status" and value not in ORDER["status"] or field == "priority" and value not in ORDER["priority"]:
                raise ToolError(f"Unsupported value in {part!r}: {field} is one of {', '.join(ORDER[field])}", category="invalid_input")
            if field in ("created", "updated") and not re.match(r"^\d{4}-\d{2}-\d{2}$", value):
                raise ToolError(f"Unsupported value in {part!r}: give a date as YYYY-MM-DD", category="invalid_input")
            filters.append((field, sign + value))
            continue
        if any(c in part for c in "<>=") and not part.startswith('"'):
            raise ToolError(f"Unsupported search operator in {part!r}: comparisons work on status, priority, created and updated (e.g. status<solved)", category="invalid_input")
        if ":" in part:
            field, value = part.split(":", 1)
            if field.lower() not in FIELDS or not value:
                raise ToolError(f"Unsupported search term {part!r}: this search answers status:, priority:, requester:, organization:, group:, assignee:, tags:, type: and keywords", category="invalid_input")
            filters.append((field.lower(), value.lower()))
            continue
        if part.upper() in ("OR", "AND", "NOT") or part.startswith(("-", "<", ">")):
            raise ToolError(f"Unsupported search operator {part!r}; give keywords and field:value terms", category="invalid_input")
        words.append(part.lower())
    users = {u["id"]: u for u in db.query("SELECT * FROM zendesk_users")}
    found = []
    for t in db.query("SELECT * FROM zendesk_tickets"):
        if not _visible(db, t):
            continue
        ok = True
        for field, value in filters:
            if field in ("status", "priority", "created", "updated") and value[:1] in "<>":
                sign = value[:2] if value[1:2] == "=" else value[:1]
                want = value[len(sign):]
                if field in ORDER:
                    have, want = ORDER[field].index(str(t[field])), ORDER[field].index(want)
                else:
                    have = str(t[field + "_at"])[:10]
                ok = {"<": have < want, ">": have > want, "<=": have <= want, ">=": have >= want}[sign]
            elif field in ("type", "ticket_type"):
                ok = value in ("ticket", str(t["type"]).lower())
            elif field == "status":
                ok = str(t["status"]) == value
            elif field == "priority":
                ok = str(t["priority"]) == value
            elif field == "tags":
                ok = value in [x.lower() for x in (_j(t["tags"]) or [])]
            elif field == "requester":
                u = users.get(t["requester_id"]) or {}
                ok = value in (str(t["requester_id"]), str(u.get("email", "")).lower())
            elif field == "organization":
                ok = value == str(t["organization_id"])
            elif field == "group":
                ok = value == str(t["group_id"])
            elif field == "assignee":
                ok = value == str(t["assignee_id"]) or (value == "none" and t["assignee_id"] is None)
            if not ok:
                break
        if not ok:
            continue
        hay = f"{t['subject']} {t['description']}".lower() + " " + str((users.get(t["requester_id"]) or {}).get("name", "")).lower()
        if all(w in hay for w in words):
            found.append(t)
    rank = {"urgent": 4, "high": 3, "normal": 2, "low": 1}
    found.sort(key=lambda t: (rank.get(t["priority"], 0) if sort_by == "priority" else str(t[sort_by if sort_by != "ticket_type" else "type"] or "")), reverse=(order == "desc"))
    out = _paged([dict(_ticket_obj(db, t), result_type="ticket") for t in found], args, "results")
    return out
