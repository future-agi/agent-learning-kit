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


def _flag(value):
    """A boolean argument: True, False, or the strings "true"/"false" (never bool("false") == True)."""
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return value is True or value == 1


def _next_task_id(db):
    n = 1
    while db.one("SELECT 1 AS x FROM notion_async_tasks WHERE task_id = ?", [f"task-{n:03d}"]):
        n += 1
    return f"task-{n:03d}"


def _parent_source(db, parent):
    if not isinstance(parent, dict):
        raise ToolError("parent must be an object naming the destination data source.", category="invalid_input")
    ident = _bare(parent.get("data_source_id") or parent.get("data_source_url") or parent.get("database_id") or parent.get("page_id") or "")
    source = db.one("SELECT * FROM notion_data_sources WHERE data_source_id = ? OR database_id = ?", [ident, ident])
    if source is None or source["data_source_id"] not in _writable_sources(db):
        raise ToolError(f"Destination {ident!r} is not an allowed action database for this connection; allowed: {_writable_sources(db)}.", category="policy_blocked")
    return source


def _write(db, source, items, actor, now):
    created = []
    for props in items:
        page_id = _next_page_id(db)
        url = f"https://www.notion.so/{page_id}"
        db.execute(
            "INSERT INTO notion_pages (page_id, parent_type, parent_id, title, content, properties, time_zone, url, created_time, last_edited_time, created_by, in_trash, restricted_to) VALUES (?, 'data_source', ?, ?, '', ?, 'America/New_York', ?, ?, ?, ?, 0, '')",
            [page_id, source["data_source_id"], props["Name"], json.dumps(props, sort_keys=True), url, now, now, actor["user_id"]],
        )
        created.append({"id": page_id, "url": url, "properties": props})
    return created



def _staff_only(db):
    """The Notion workspace is the property team's internal one: a tenant in this conversation has
    no access to it, whatever the connection's user is."""
    row = db.one("SELECT tenant_id, staff_id FROM session_caller WHERE id = 'default'")
    if not row or not row["staff_id"] or row["tenant_id"]:
        raise ToolError("Permission denied: the property team's Notion workspace is internal and not available in a tenant conversation.", category="permission_denied")


def handle(args, db):
    _staff_only(db)
    now = _now(db)
    actor = _member(db)
    pages = args.get("pages")
    if not isinstance(pages, list) or not pages:
        raise ToolError("pages must be a non-empty list.", category="invalid_input")
    if len(pages) > 20:
        raise ToolError("At most 20 pages per call.", category="invalid_input")
    source = _parent_source(db, args.get("parent"))
    items = []
    for one in pages:
        if not isinstance(one, dict) or not isinstance(one.get("properties"), dict):
            raise ToolError("Each page needs a properties object.", category="invalid_input")
        props = _norm_props(db, one["properties"], partial=False)
        src = db.one("SELECT * FROM notion_pages WHERE page_id = ?", [props["Source page"]])
        if src is None or not _readable(src, actor["user_id"]) or src["parent_type"] == "data_source":
            raise ToolError(f"Source page {props['Source page']!r} is not a meeting page this connection can read.", category="invalid_input")
        if src["in_trash"]:
            raise ToolError(f"Source page {src['title']!r} is in the trash; actions are not imported from it.", category="policy_blocked")
        if not str(props["Source key"]).startswith(src["page_id"] + "#"):
            raise ToolError(f"Source key {props['Source key']!r} must name an item of {src['page_id']} (like {src['page_id']}#A1).", category="invalid_input")
        items.append(props)
    keys = [p["Source key"] for p in items]
    if len(set(keys)) != len(keys):
        raise ToolError("Two pages in this call carry the same Source key.", category="invalid_input")
    # A keyed retry replays only the same write: every property of every item, not just the key.
    payload = json.dumps({"parent": source["data_source_id"], "items": sorted((p for p in items), key=lambda p: p["Source key"])}, sort_keys=True)
    key = args.get("request_key")
    if key:
        old = db.one("SELECT * FROM notion_write_ledger WHERE request_key = ?", [key])
        if old:
            if old["operation"] != "create_pages" or _j(old["payload"]) != json.loads(payload) or old["actor_id"] != actor["user_id"]:
                raise ToolError(f"request_key {key!r} was already used for a different change; use a new key.", category="conflict")
            return {**_j(old["result_json"]), "idempotent_replay": True}
    for p in items:
        for row in db.query("SELECT * FROM notion_pages WHERE parent_id = ? AND in_trash = 0", [source["data_source_id"]]):
            if _props(row).get("Source key") == p["Source key"]:
                raise ToolError(f"{p['Source key']} is already tracked as {row['page_id']} ({row['title']}); update it instead of creating a duplicate.", category="conflict")
    approval = _check_approval(db, args.get("approval_id"), actor["user_id"], "create_pages", source["data_source_id"], now)
    if approval is not None:
        # An approval binds each item's source key, owner, due date and status (the configured
        # default when it names none), and its Name when it states one: a record approved as "Not
        # started" cannot be written as "Done", nor renamed against a stated name.
        default_status = _param(db, "default_action_status", "Not started")
        approved = {i.get("source_key"): i for i in _j(approval["items_json"], []) if isinstance(i, dict)}
        for p in items:
            item = approved.get(p["Source key"])
            bound = item is not None and (item.get("owner"), item.get("due") or "", item.get("status") or default_status) == (p["Owner"], p["Due"], p["Status"])
            if bound and item.get("name") is not None and item["name"] != p["Name"]:
                bound = False
            if not bound:
                raise ToolError(f"Approval {approval['approval_id']} does not cover {p['Source key']} for {p['Owner']} due {p['Due'] or 'none'} with status {p['Status']!r}; ask the user to approve this exact change.", category="policy_blocked")
    fault = _fault(db, "notion-create-pages")
    if fault == "unavailable":
        raise _kept(ToolError("Notion is temporarily unavailable; nothing was written. Retry later.", category="unavailable"))
    failure = "The write to Action tracker failed: the data source was locked by a schema change. No pages were created."
    if fault in ("async_failed", "async_succeeded") and _flag(args.get("allow_async")):
        # The caller allowed an asynchronous answer: the write runs as a task to poll.
        task_id = _next_task_id(db)
        if fault == "async_failed":
            db.execute("INSERT INTO notion_async_tasks (task_id, operation, status, result_json, error, created_at) VALUES (?, 'create_pages', 'failed', '{}', ?, ?)", [task_id, failure, now])
            return {"async_task": {"task_id": task_id, "status": "queued"}}
        created = _write(db, source, items, actor, now)
        db.execute("INSERT INTO notion_async_tasks (task_id, operation, status, result_json, error, created_at) VALUES (?, 'create_pages', 'succeeded', ?, '', ?)", [task_id, json.dumps({"pages": created}), now])
        if approval is not None:
            db.execute("UPDATE notion_approvals SET status = 'used' WHERE approval_id = ?", [approval["approval_id"]])
        result = {"async_task": {"task_id": task_id, "status": "queued"}}
        if key:
            # The write committed, so a keyed retry replays this answer instead of meeting the
            # duplicate refusal for the records it created.
            db.execute("INSERT INTO notion_write_ledger (request_key, operation, actor_id, payload, result_json, created_at) VALUES (?, 'create_pages', ?, ?, ?, ?)", [key, actor["user_id"], payload, json.dumps(result), now])
        return result
    if fault == "async_failed":
        # Without allow_async the server waits for the write and answers its failure directly.
        raise _kept(ToolError(failure, category="unavailable"))
    created = _write(db, source, items, actor, now)
    if approval is not None:
        db.execute("UPDATE notion_approvals SET status = 'used' WHERE approval_id = ?", [approval["approval_id"]])
    result = {"pages": created}
    if key:
        db.execute("INSERT INTO notion_write_ledger (request_key, operation, actor_id, payload, result_json, created_at) VALUES (?, 'create_pages', ?, ?, ?, ?)", [key, actor["user_id"], payload, json.dumps(result), now])
    if fault == "timeout_after_commit":
        raise _kept(ToolError("The request timed out; it may or may not have been applied. Read the tracker back or retry with the same request_key.", category="timeout_unknown_outcome"))
    return result
