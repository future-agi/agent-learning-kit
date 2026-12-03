import json

def _j(value):
    """A JSON column as a value: text on SQLite, already parsed on PostgreSQL."""
    if value is None or value == "":
        return None
    return json.loads(value) if isinstance(value, str) else value


_PRIORITIES = ("Highest", "High", "Medium", "Low", "Lowest")
_STANDARD = {"summary": "summary", "description": "description", "priority": "priority", "assignee": "assignee", "labels": "labels", "duedate": "duedate", "due date": "duedate"}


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
    if row is None or not _access(db, row["project_key"])["can_browse"] or row["restricted"]:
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

import re

_CLAUSE = re.compile(r"""^\s*(?P<field>"[^"]+"|'[^']+'|[A-Za-z_][\w.]*)\s*(?P<op>!=|=|~|\bnot in\b|\bin\b)\s*(?P<value>.+?)\s*$""", re.IGNORECASE)


def _values(raw):
    raw = raw.strip()
    if raw.startswith("(") and raw.endswith(")"):
        raw = raw[1:-1]
        return [v.strip().strip("'\"") for v in raw.split(",") if v.strip()]
    return [raw.strip("'\"")]


def handle(args, db):
    _site(db, args.get("cloudId"))
    jql = str(args.get("jql") or "").strip()
    if not jql:
        raise ToolError("jql is required.", category="invalid_input")
    mode = args.get("searchResultMode") or "issues"
    if mode not in ("issues", "count", "all"):
        raise ToolError(f"Unknown searchResultMode {mode!r}.", category="invalid_input")
    limit = args.get("maxResults") or 50
    if isinstance(limit, bool) or not isinstance(limit, (int, float)) or limit < 1:
        raise ToolError("maxResults must be a positive number.", category="invalid_input")
    limit = min(int(limit), 100)
    offset = 0
    if args.get("nextPageToken"):
        try:
            offset = int(args["nextPageToken"])
        except ValueError:
            raise ToolError("Invalid nextPageToken.", category="invalid_input")
    body = re.split(r"\border\s+by\b", jql, flags=re.IGNORECASE)[0].strip()
    clauses = [c for c in re.split(r"\s+and\s+", body, flags=re.IGNORECASE) if c.strip()] if body else []
    tests = []
    for clause in clauses:
        m = _CLAUSE.match(clause)
        if not m:
            raise ToolError(f"JQL could not be parsed near {clause!r}.", category="invalid_input")
        field = m.group("field").strip("'\"").lower()
        op = m.group("op").lower()
        tests.append((field, op, _values(m.group("value"))))
    rows = db.query("SELECT * FROM jira_issues ORDER BY updated DESC, issue_key")
    actor = _actor(db)
    known = {f["name"].lower() for f in db.query("SELECT name FROM jira_type_fields")} | {f["field_key"].lower() for f in db.query("SELECT field_key FROM jira_type_fields")}
    found = []
    for row in rows:
        if row["restricted"] or not _access(db, row["project_key"])["can_browse"]:
            continue
        custom = (_j(row["custom"]) or {})
        names = {f["name"].lower(): f["field_key"] for f in db.query("SELECT field_key, name FROM jira_type_fields WHERE project_key = ? AND issue_type_id = ?", [row["project_key"], row["issue_type_id"]])}
        type_name = _type(db, row["project_key"], row["issue_type_id"])["name"]
        ok = True
        for field, op, values in tests:
            if field == "project":
                have = [row["project_key"]]
            elif field in ("key", "issuekey", "id"):
                have = [row["issue_key"], row["issue_id"]]
            elif field == "status":
                have = [row["status"]]
            elif field == "statuscategory":
                have = ["Done" if row["status"] in ("Done", "Closed", "Resolved", "Cancelled") else "To Do"]
            elif field in ("assignee", "reporter"):
                who = row[field]
                values = [actor if v.lower() == "currentuser()" else v for v in values]
                have = [who] if who else ["EMPTY"]
            elif field == "priority":
                have = [row["priority"]]
            elif field in ("issuetype", "type"):
                have = [type_name, row["issue_type_id"]]
            elif field == "labels":
                have = (_j(row["labels"]) or [])
            elif field in ("summary", "description"):
                have = [row[field]]
            elif field == "text":
                have = [row["summary"] + " " + row["description"] + " " + " ".join(str(v) for v in custom.values())]
            elif field in names or field in custom or field in known:
                key = names.get(field, field)
                have = [str(custom.get(key, ""))]
            elif field == "duedate":
                have = [row["duedate"] or ""]
            else:
                raise ToolError(f"Field {field!r} does not exist or you do not have permission to view it.", category="invalid_input")
            low = [str(h).lower() for h in have]
            if op == "~":
                hit = all(any(w in h for h in low) for v in values for w in v.lower().split())
            elif op in ("=", "in"):
                hit = any(v.lower() in low for v in values)
            else:
                hit = not any(v.lower() in low for v in values)
            if not hit:
                ok = False
                break
        if ok:
            found.append(row)
    if mode == "count":
        return {"issues": [], "total": len(found), "isLast": True}
    page = found[offset: offset + limit]
    out = {"issues": [{"id": r["issue_id"], "key": r["issue_key"], "fields": _fields(db, r, full=False)} for r in page], "isLast": offset + limit >= len(found)}
    if offset + limit < len(found):
        out["nextPageToken"] = str(offset + limit)
    if mode == "all":
        out["total"] = len(found)
    return out
