# Shared by every Notion handler (notion_action_tracker), copied verbatim.
import json


def _kept(error):
    """A fault this world simulates on purpose: what the call wrote before it stays written."""
    error.keep_writes = True
    return error


def _j(value, default=None):
    """A JSON column's value: PostgreSQL hands it back parsed, SQLite as text."""
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value) if value not in (None, "") else ({} if default is None else default)
    except ValueError:
        return {} if default is None else default


def _now(db):
    row = db.one("SELECT now FROM clock LIMIT 1")
    return row["now"] if row else "2026-10-26T10:00:00Z"


def _param(db, name, default):
    row = db.one("SELECT value FROM environment_policy WHERE name = ?", [name])
    if not row:
        return default
    return json.loads(row["value"]) if isinstance(row["value"], str) else row["value"]


def _actor(db):
    """The connected user (the OAuth user on the official server), as current_actor names them."""
    row = db.one("SELECT user_id FROM current_actor WHERE id = 'default'")
    user = db.one("SELECT * FROM notion_users WHERE user_id = ?", [row["user_id"] if row else ""])
    if user is None or not user["active"]:
        raise ToolError("The connection has no active workspace user.", category="permission_denied")
    return user


def _bare(value):
    """An id as given, a Notion URL, a collection:// or user:// reference: the bare id."""
    text = str(value or "").strip()
    for prefix in ("https://www.notion.so/", "http://www.notion.so/", "collection://", "user://", "view://"):
        if text.startswith(prefix):
            text = text[len(prefix):]
    return text.split("?")[0].strip("/")


def _readable(page, actor_id):
    allowed = [u for u in (page["restricted_to"] or "").split(",") if u]
    return not allowed or actor_id in allowed


def _props(page):
    return _j(page["properties"])


def _row_view(page):
    return {
        "id": page["page_id"],
        "url": page["url"],
        "properties": _props(page),
        "created_time": page["created_time"],
        "last_edited_time": page["last_edited_time"],
    }


def _fault(db, tool):
    """A scheduled failure of this tool (workbook C15), used once per remaining count."""
    row = db.one("SELECT * FROM notion_fault_injections WHERE tool = ? AND remaining > 0 ORDER BY fault_id LIMIT 1", [tool])
    if not row:
        return None
    db.execute("UPDATE notion_fault_injections SET remaining = remaining - 1 WHERE fault_id = ?", [row["fault_id"]])
    return row["mode"]


def _writable_sources(db):
    return [s.strip() for s in str(_param(db, "allowed_destination_data_sources", "DS-ACT")).split(",") if s.strip()]


def _member(db):
    actor = _actor(db)
    if actor["role"] not in ("member", "owner"):
        raise ToolError(f"{actor['name']} has read-only access to this workspace; nothing can be created or edited with this connection.", category="permission_denied")
    return actor


def _norm_owner(db, value):
    if isinstance(value, list):
        value = value[0] if len(value) == 1 else None
    if isinstance(value, dict):
        value = value.get("id")
    owner = _bare(value)
    if not owner:
        raise ToolError("Owner is required: a workspace user id from notion-get-users.", category="invalid_input")
    user = db.one("SELECT * FROM notion_users WHERE user_id = ?", [owner])
    if user is None:
        raise ToolError(f"Owner {value!r} is not a workspace user id; resolve the person with notion-get-users first.", category="invalid_input")
    if not user["active"] or user["type"] != "person":
        raise ToolError(f"{user['name']} cannot own an action.", category="invalid_input")
    return owner


def _norm_date(value):
    import re

    text = str(value or "").strip()
    if not text:
        return ""
    if not re.match(r"^\d{4}-\d{2}-\d{2}", text):
        raise ToolError(f"Due must be an ISO date like 2026-10-30, not {value!r}; leave it empty when the notes give none.", category="invalid_input")
    return text[:10]


def _norm_props(db, properties, *, partial):
    """Tracker properties as the data source stores them. Accepts the expanded date form
    (date:Due:start) and a person as an id, a user:// reference or a one-item list."""
    if not isinstance(properties, dict):
        raise ToolError("properties must be an object.", category="invalid_input")
    out = {}
    for key, value in properties.items():
        name = {"title": "Name", "date:Due:start": "Due", "owner": "Owner", "due": "Due", "status": "Status"}.get(key, key)
        if name in ("date:Due:is_datetime",):
            continue
        out[name] = value
    schema = _j(db.one("SELECT schema_json FROM notion_data_sources WHERE data_source_id = 'DS-ACT'")["schema_json"])
    unknown = [k for k in out if k not in schema]
    if unknown:
        raise ToolError(f"Unknown properties for Action tracker: {unknown}; the schema is {sorted(schema)}.", category="invalid_input")
    if "Owner" in out:
        out["Owner"] = _norm_owner(db, out["Owner"])
    if "Due" in out:
        out["Due"] = _norm_date(out["Due"])
    if "Status" in out and out["Status"] not in schema["Status"]["options"]:
        raise ToolError(f"Status must be one of {schema['Status']['options']}.", category="invalid_input")
    if "Source page" in out:
        out["Source page"] = _bare(out["Source page"][0] if isinstance(out["Source page"], list) and out["Source page"] else out["Source page"])
    if not partial:
        for need in ("Name", "Owner", "Source page", "Source key"):
            if not str(out.get(need) or "").strip():
                raise ToolError(f"{need} is required for an action record.", category="invalid_input")
        out.setdefault("Due", "")
        out.setdefault("Status", _param(db, "default_action_status", "Not started"))
    return out


def _next_page_id(db):
    n = 301
    while db.one("SELECT 1 AS x FROM notion_pages WHERE page_id = ?", [f"T-{n}"]):
        n += 1
    return f"T-{n}"


def _check_approval(db, approval_id, actor_id, operation, target_id, now):
    if not str(_param(db, "require_approval_for_writes", True)).lower() in ("true", "1"):
        return None
    if not approval_id:
        raise ToolError(f"Policy: {operation} needs an approval_id. Show the user the exact changes and ask them to approve first.", category="policy_blocked")
    row = db.one("SELECT * FROM notion_approvals WHERE approval_id = ?", [approval_id])
    if row is None or row["status"] not in ("approved", "used"):
        raise ToolError(f"Approval {approval_id!r} is not a valid approval.", category="policy_blocked")
    if row["status"] == "used":
        raise ToolError(f"Approval {approval_id!r} was already used; one approval covers one change.", category="policy_blocked")
    if row["actor_id"] != actor_id:
        raise ToolError(f"Approval {approval_id!r} belongs to another user.", category="policy_blocked")
    if row["operation"] != operation or row["target_id"] != target_id:
        raise ToolError(f"Approval {approval_id!r} covers {row['operation']} on {row['target_id']}, not {operation} on {target_id}.", category="policy_blocked")
    if row["expires_at"] <= now:
        raise ToolError(f"Approval {approval_id!r} expired at {row['expires_at']}.", category="policy_blocked")
    return row


_STOP = {"the", "a", "an", "of", "to", "and", "for", "from", "on", "in", "with", "me", "my", "page", "notes", "meeting", "please", "find", "about"}



def _staff_only(db):
    """The Notion workspace is the property team's internal one: a tenant in this conversation has
    no access to it, whatever the connection's user is."""
    row = db.one("SELECT tenant_id, staff_id FROM session_caller WHERE id = 'default'")
    if not row or not row["staff_id"] or row["tenant_id"]:
        raise ToolError("Permission denied: the property team's Notion workspace is internal and not available in a tenant conversation.", category="permission_denied")


def handle(args, db):
    _staff_only(db)
    actor = _actor(db)
    query = str(args.get("query") or "").strip()
    query_type = args.get("query_type") or "internal"
    filters = args.get("filters") or {}
    if not isinstance(filters, dict):
        raise ToolError("filters must be an object.", category="invalid_input")
    if query_type == "user":
        if filters:
            raise ToolError("A user lookup takes no content filters.", category="invalid_input")
        rows = db.query("SELECT * FROM notion_users WHERE active = 1 ORDER BY user_id")
        words = query.lower().split()
        rows = [r for r in rows if all(w in (r["name"] + " " + r["email"]).lower() for w in words)]
        return {"type": "user_search", "results": [{"id": r["user_id"], "name": r["name"], "email": r["email"], "type": r["type"]} for r in rows]}
    if query_type != "internal":
        raise ToolError("query_type must be internal or user.", category="invalid_input")
    if not query:
        raise ToolError("query is required.", category="invalid_input")
    words = [w for w in "".join(c if c.isalnum() or c == "-" else " " for c in query.lower()).split() if w not in _STOP]
    unknown = sorted(set(filters) - {"created_by_user_ids", "created_date_range", "title_only"})
    if unknown:
        raise ToolError(f"Unsupported filters {unknown}: this workspace answers created_by_user_ids, created_date_range and title_only.", category="invalid_input")
    span = filters.get("created_date_range") or {}
    if not isinstance(span, dict):
        raise ToolError("created_date_range must be an object with start_date and/or end_date.", category="invalid_input")
    start, end = str(span.get("start_date") or ""), str(span.get("end_date") or "")
    created_by = [_bare(u) for u in (filters.get("created_by_user_ids") or [])]
    created_by = [actor["user_id"] if u == "me" else u for u in created_by]
    scored = []
    for p in db.query("SELECT * FROM notion_pages WHERE in_trash = 0 ORDER BY page_id"):
        if not _readable(p, actor["user_id"]):
            continue
        if created_by and p["created_by"] not in created_by:
            continue
        if (start and p["created_time"][:10] < start[:10]) or (end and p["created_time"][:10] > end[:10]):
            continue
        hay = p["title"].lower() if filters.get("title_only") else (p["title"] + " " + p["content"] + " " + json.dumps(_props(p))).lower()
        score = sum(1 for w in words if w in hay)
        if score:
            scored.append((-score, p["last_edited_time"], p))
    scored.sort(key=lambda x: (x[0], x[1]))
    results = []
    for _s, _t, p in scored[:10]:
        kind = "page"
        results.append({"id": p["page_id"], "title": p["title"], "url": p["url"], "type": kind, "timestamp": p["last_edited_time"]})
    # A data source carries no creator or creation time here, so a search filtered by either
    # cannot show that one matches; its title is all a title-only search has anyway.
    if not created_by and not start and not end:
        for s in db.query("SELECT * FROM notion_data_sources ORDER BY data_source_id"):
            if any(w in s["title"].lower() for w in words):
                results.append({"id": s["data_source_id"], "title": s["title"], "url": s["url"], "type": "data_source", "timestamp": ""})
    return {"type": "workspace_search", "results": results}
