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

def handle(args, db):
    _service(db)
    subject = str(args.get("subject") or "").strip()
    body = str(args.get("comment_body") or "").strip()
    if not subject or not body:
        raise ToolError("subject and comment_body are required", category="invalid_input")
    requester = _int(args.get("requester_id"), "requester_id")
    u = db.one("SELECT * FROM zendesk_users WHERE id = ?", [requester])
    if u is None:
        raise ToolError(f"User {requester} not found", category="not_found")
    priority = args.get("priority") or "normal"
    if priority not in ("low", "normal", "high", "urgent"):
        raise ToolError("priority must be low, normal, high or urgent", category="invalid_input")
    kind = args.get("type") or "question"
    if kind not in ("problem", "incident", "question", "task"):
        raise ToolError("type must be problem, incident, question or task", category="invalid_input")
    group = _int(args["group_id"], "group_id") if args.get("group_id") is not None else None
    if group is not None and group not in _member_groups(db):
        raise ToolError(f"This connection cannot file into group {group}", category="permission_denied")
    tags = args.get("tags") or []
    if not isinstance(tags, list) or not all(isinstance(x, str) for x in tags):
        raise ToolError("tags must be a list of strings", category="invalid_input")
    approved = _approved_tags(db)
    if approved and set(tags) - approved:
        raise ToolError(f"tags {sorted(set(tags) - approved)} are not on the approved tag list", category="policy_blocked")
    if not _may_create(db, u):
        raise ToolError("A ticket is filed only for the person in this conversation", category="permission_denied")
    key = args.get("external_id")
    if key is not None and (not isinstance(key, str) or not key.strip()):
        raise ToolError("external_id must be a non-empty string", category="invalid_input")
    if key:
        prior = db.one("SELECT * FROM zendesk_tickets WHERE external_id = ?", [key])
        if prior:
            if prior["requester_id"] != requester or prior["subject"] != subject:
                raise ToolError(f"external_id {key!r} already names ticket {prior['id']}, a different ticket", category="conflict")
            return {"ticket": _ticket_obj(db, prior), "applied": False, "idempotent": True}
    if args.get("confirmed") is not True:
        # The first comment is public and authored as the requester: Zendesk emails it to them, so nothing is
        # filed until the person approved exactly this ticket.
        return {"proposed": {"subject": subject, "comment_body": body, "requester_id": requester, "priority": priority, "type": kind,
                             "group_id": group, "tags": tags}, "applied": False,
                "note": "Nothing was created. The first comment is public and emailed to the requester: show the subject and comment to the person and call again with confirmed=true once they approve."}
    tid = 1 + max([r["id"] for r in db.query("SELECT id FROM zendesk_tickets")] or [3000])
    now = _now(db)
    db.execute("INSERT INTO zendesk_tickets (id, subject, description, status, priority, type, requester_id, assignee_id, organization_id, group_id, tags, custom_fields, ticket_form_id, brand_id, created_at, updated_at, external_id) VALUES (?, ?, ?, 'new', ?, ?, ?, NULL, ?, ?, ?, ?, NULL, ?, ?, ?, ?)",
               [tid, subject, body, priority, kind, requester, u["organization_id"], group, json.dumps(tags), json.dumps({}), 1, now, now, key])
    cid = 1 + max([r["id"] for r in db.query("SELECT id FROM zendesk_comments")] or [70000])
    db.execute("INSERT INTO zendesk_comments (id, ticket_id, author_id, body, public, created_at, sensitive) VALUES (?, ?, ?, ?, TRUE, ?, '')", [cid, tid, requester, body, now])
    _audit(db, tid, "status", "", "new", now)
    return {"ticket": _ticket_obj(db, db.one("SELECT * FROM zendesk_tickets WHERE id = ?", [tid])), "applied": True, "idempotent": False}
