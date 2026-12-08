import json

def _j(value):
    """A JSON column as a value: text on SQLite, already parsed on PostgreSQL."""
    if value is None or value == "":
        return None
    return json.loads(value) if isinstance(value, str) else value


_PRIORITIES = ("Highest", "High", "Medium", "Low", "Lowest")
_STANDARD = {"summary": "summary", "description": "description", "priority": "priority", "assignee": "assignee", "labels": "labels", "duedate": "duedate", "due date": "duedate"}


def _in_caller_scope(db, row):
    """An operations item that names a claim is read, written or named only for the verified
    policyholder whose claim it is: another policyholder's claim and its special-handling reason are
    not the caller's to hear, and before verification no claim's item is. Items that name no claim
    (the CAT event) are the desk's to read."""
    claim = (_j(row["custom"]) or {}).get("customfield_30011")
    if claim in (None, ""):
        return True
    me = db.one("SELECT policyholder_id FROM session_caller WHERE id = 'default' AND verified = 1")
    if me is None:
        return False
    return db.one("SELECT 1 FROM claims WHERE upper(claim_id) = upper(?) AND policyholder_id = ?", [str(claim).strip(), me["policyholder_id"]]) is not None


def _body_text(value, fmt, what):
    """A rich-text body as stored: markdown as given, html turned into plain text; any other format
    is refused rather than stored under the wrong one."""
    fmt = (fmt or "markdown").strip().lower() if isinstance(fmt, str) or fmt is None else fmt
    if fmt == "markdown":
        return value
    if fmt == "html":
        import html as _html
        import re as _re
        text = _re.sub(r"(?i)<br\s*/?>|</p\s*>|</li\s*>|</h[1-6]\s*>", "\n", str(value))
        text = _re.sub(r"(?i)<li[^>]*>", "- ", text)
        text = _html.unescape(_re.sub(r"<[^>]+>", "", text))
        return "\n".join(line.strip() for line in text.splitlines()).strip()
    raise ToolError(f"contentFormat for {what} must be markdown or html, not {fmt!r}.", category="invalid_input")


def _available(db):
    """The Jira site answers unless the scenario takes it down (jira_service_available false)."""
    row = db.one("SELECT value FROM environment_policy WHERE name = 'jira_service_available'")
    if row is not None and _j(row["value"]) in (False, "false"):
        raise ToolError("Jira is temporarily unavailable (503). Nothing was read or changed; retry later.", category="unavailable")


def _site(db, cloud_id):
    _available(db)
    cloud_id = str(cloud_id or "").strip().rstrip("/")
    if not cloud_id:
        raise ToolError("cloudId is required: call getAccessibleAtlassianResources first.", category="invalid_input")
    for site in db.query("SELECT * FROM jira_sites"):
        host = site["url"].split("://", 1)[-1].rstrip("/")
        if cloud_id in (site["cloud_id"], site["url"].rstrip("/"), host):
            return site
    raise ToolError(f"No accessible Atlassian site matches cloudId {cloud_id!r}.", category="not_found")


def _actor(db):
    row = db.one("SELECT user_id FROM current_actor WHERE id = 'default'")
    return row["user_id"] if row else None


def _access(db, project_key):
    row = db.one("SELECT * FROM jira_project_access WHERE project_key = ? AND account_id = ?", [project_key, _actor(db)])
    return row or {"can_browse": 0, "can_create": 0, "can_edit": 0, "can_close": 0}


def _issue(db, key):
    """The issue by key, id or URL, or not found: an issue in a project the user cannot browse, or a
    restricted one, is answered exactly like a missing one (Jira does not reveal it exists)."""
    key = str(key or "").strip().rstrip("/").split("/")[-1]
    if not key:
        raise ToolError("issueIdOrKey is required.", category="invalid_input")
    row = db.one("SELECT * FROM jira_issues WHERE upper(issue_key) = upper(?) OR issue_id = ?", [key, key])
    if row is None or not _access(db, row["project_key"])["can_browse"] or row["restricted"] or not _in_caller_scope(db, row):
        raise ToolError(f"Issue {key} does not exist or you do not have permission to see it.", category="not_found")
    return row


def _project(db, key):
    key = str(key or "").strip()
    row = db.one("SELECT * FROM jira_projects WHERE upper(project_key) = upper(?) OR project_id = ?", [key, key])
    if row is None or not _access(db, row["project_key"])["can_browse"]:
        raise ToolError(f"No project could be found with key {key!r}, or you do not have permission to view it.", category="not_found")
    return row


def _user(db, account_id):
    if not account_id:
        return None
    u = db.one("SELECT * FROM jira_users WHERE account_id = ?", [account_id])
    return {"accountId": account_id, "displayName": u["display_name"] if u else account_id, "active": bool(u["active"]) if u else False}


def _type(db, project_key, type_id):
    t = db.one("SELECT * FROM jira_issue_types WHERE project_key = ? AND issue_type_id = ?", [project_key, type_id])
    return {"id": type_id, "name": t["name"] if t else type_id}


def _now(db):
    row = db.one("SELECT now FROM clock")
    return row["now"] if row else "2026-11-20T10:00:00Z"


def _fields(db, row, full=True):
    p = db.one("SELECT * FROM jira_projects WHERE project_key = ?", [row["project_key"]])
    out = {
        "summary": row["summary"],
        "status": {"name": row["status"]},
        "priority": {"name": row["priority"]},
        "assignee": _user(db, row["assignee"]),
        "issuetype": _type(db, row["project_key"], row["issue_type_id"]),
        "project": {"key": row["project_key"], "name": p["name"] if p else row["project_key"]},
        "labels": (_j(row["labels"]) or []),
        "duedate": row["duedate"],
        "updated": row["updated"],
    }
    if full:
        out["description"] = row["description"]
        out["reporter"] = _user(db, row["reporter"])
        out["created"] = row["created"]
        out["comment"] = {"total": len(db.query("SELECT comment_id FROM jira_comments WHERE issue_key = ?", [row["issue_key"]]))}
        names = {f["field_key"]: f["name"] for f in db.query("SELECT field_key, name FROM jira_type_fields WHERE project_key = ? AND issue_type_id = ?", [row["project_key"], row["issue_type_id"]])}
        for key, value in sorted((_j(row["custom"]) or {}).items()):
            out[key] = value
        out["names"] = {k: v for k, v in sorted(names.items()) if k.startswith("customfield_")}
    return out


def _resolve_fields(db, project_key, type_id, given):
    """Field values keyed by field key, from names or keys as given."""
    meta = db.query("SELECT * FROM jira_type_fields WHERE project_key = ? AND issue_type_id = ?", [project_key, type_id])
    by_name = {}
    for f in meta:
        by_name[f["field_key"].lower()] = f["field_key"]
        by_name[f["name"].lower()] = f["field_key"]
    out = {}
    for name, value in (given or {}).items():
        key = by_name.get(str(name).strip().lower()) or _STANDARD.get(str(name).strip().lower())
        if key is None:
            raise ToolError(f"Field {name!r} cannot be set: it is not on the {project_key} screen for this work item type.", category="invalid_input")
        if isinstance(value, dict) and set(value) <= {"value", "name", "id", "accountId"}:
            value = value.get("value") or value.get("name") or value.get("accountId") or value.get("id")
        out[key] = value
    return out, {f["field_key"]: f for f in meta}


def _validate(db, project_key, values, meta):
    for key, value in values.items():
        f = meta.get(key)
        if key == "priority" and value is not None and value not in _PRIORITIES:
            raise ToolError(f"Priority {value!r} is not valid; use one of {', '.join(_PRIORITIES)}.", category="invalid_input")
        if key == "duedate" and value not in (None, ""):
            import datetime
            try:
                datetime.date.fromisoformat(str(value))
            except ValueError:
                raise ToolError(f"Due date {value!r} is not a date in the format yyyy-MM-dd.", category="invalid_input")
        if key == "assignee" and value not in (None, ""):
            u = db.one("SELECT * FROM jira_users WHERE account_id = ?", [value])
            ok = db.one("SELECT 1 FROM jira_assignable WHERE project_key = ? AND account_id = ?", [project_key, value])
            if u is None or not u["active"] or ok is None:
                raise ToolError(f"User {value!r} cannot be assigned issues in project {project_key}.", category="invalid_input")
        if f is not None and f["allowed_values"] and value not in (None, ""):
            allowed = _j(f["allowed_values"])
            if value not in allowed:
                raise ToolError(f"{f['name']}: {value!r} is not an allowed value ({', '.join(allowed)}).", category="invalid_input")
        if f is not None and f["field_type"] == "number" and value not in (None, ""):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ToolError(f"{f['name']} must be a number.", category="invalid_input")

def handle(args, db):
    _site(db, args.get("cloudId"))
    p = _project(db, args.get("projectKey"))
    if not _access(db, p["project_key"])["can_create"]:
        raise ToolError(f"You do not have permission to create issues in project {p['project_key']}.", category="permission_denied")
    type_name = str(args.get("issueType") or "").strip()
    t = db.one("SELECT * FROM jira_issue_types WHERE project_key = ? AND (lower(name) = lower(?) OR issue_type_id = ?)", [p["project_key"], type_name, type_name])
    if t is None:
        raise ToolError(f"Issue type {type_name!r} is not valid in project {p['project_key']}.", category="invalid_input")
    summary = str(args.get("summary") or "").strip()
    if not summary:
        raise ToolError("Summary is required.", category="invalid_input")
    if args.get("parent"):
        raise ToolError("This work item type has no parent.", category="invalid_input")
    given = dict(args.get("additional_fields") or {})
    for name in ("priority", "assignee", "labels", "description"):
        if args.get(name) is not None:
            given[name] = args[name]
    values, meta = _resolve_fields(db, p["project_key"], t["issue_type_id"], given)
    if values.get("description") is not None:
        values["description"] = _body_text(values["description"], args.get("contentFormat"), "the description")
    values.setdefault("priority", "Medium")
    _validate(db, p["project_key"], values, meta)
    if not _in_caller_scope(db, {"project_key": p["project_key"], "custom": json.dumps({k: v for k, v in values.items() if k.startswith("customfield_")})}):
        raise ToolError("A work item can name only the records of the person this conversation is with.", category="permission_denied")
    present = dict(values, summary=summary)
    missing = [f["name"] for k, f in meta.items() if f["required"] and present.get(k) in (None, "", [])]
    if missing:
        raise ToolError(f"Required fields are missing for {t['name']} in {p['project_key']}: {', '.join(missing)}.", category="invalid_input")
    labels = values.pop("labels", None) or []
    if isinstance(labels, str):
        labels = [labels]
    numbers = [int(r["issue_key"].split("-")[1]) for r in db.query("SELECT issue_key FROM jira_issues WHERE project_key = ?", [p["project_key"]])]
    key = f"{p['project_key']}-{max(numbers or [0]) + 1}"
    issue_id = str(10000 + len(db.query("SELECT issue_id FROM jira_issues")) + 1)
    while db.one("SELECT 1 FROM jira_issues WHERE issue_id = ?", [issue_id]):
        issue_id = str(int(issue_id) + 1)
    standard = {k: values.pop(k, None) for k in ("description", "priority", "assignee", "duedate")}
    now = _now(db)
    db.execute(
        "INSERT INTO jira_issues (issue_id, issue_key, project_key, issue_type_id, summary, description, status, priority, assignee, reporter, labels, duedate, custom, created, updated, restricted) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
        [issue_id, key, p["project_key"], t["issue_type_id"], summary, standard["description"] or "", "To Do", standard["priority"], standard["assignee"] or None, _actor(db), json.dumps(sorted(labels)), standard["duedate"] or None, json.dumps(values, sort_keys=True), now, now],
    )
    site = db.one("SELECT url FROM jira_sites")
    return {"id": issue_id, "key": key, "self": f"{site['url'] if site else ''}/rest/api/3/issue/{issue_id}"}
