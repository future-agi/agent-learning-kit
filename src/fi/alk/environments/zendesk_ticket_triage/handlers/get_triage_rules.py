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


def _may_see(db, t):
    """The triage connection acts as its agent user: every ticket outside a restricted group."""
    return True


def _may_change(db, t, change):
    return None


def _may_create(db, user):
    return True

def handle(args, db):
    _service(db)
    groups = {g["id"]: g["name"] for g in db.query("SELECT * FROM zendesk_groups")}
    return {
        "categories": [{"category": r["category"], "group_id": r["group_id"], "group": groups.get(r["group_id"]), "priority": r["priority"], "tag": r["tag"]}
                       for r in db.query("SELECT * FROM zendesk_triage_rules ORDER BY category")],
        "vip_minimum_priority": _policy(db, "vip_minimum_priority", "high"),
        "sla_risk_minutes": _policy(db, "sla_risk_minutes", 60),
        "sla_risk_minimum_priority": "high",
        "sla_breached": "priority urgent, group Escalations, tag sla_risk",
        "approved_tags": sorted(_approved_tags(db)),
        "unknown_remedy": "no approved snippet covers the failure: tag needs_remedy, add an internal note asking Escalations for an approved remedy, never solve",
        "snippets": [{"id": s["id"], "category": s["category"], "title": s["title"], "body": s["body"], "covers": s["covers"]}
                     for s in db.query("SELECT * FROM zendesk_snippets ORDER BY id")],
        "public_replies_enabled": bool(_policy(db, "public_replies_enabled", False)),
        "solve_allowed": bool(_policy(db, "solve_allowed", False)),
        "provider": "Workato (Zendesk Ticket Management MCP server); not a Zendesk-maintained server",
    }
