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

import re

_FIELD = re.compile(r"\s*(\"[^\"]*\"|'[^']*'|[A-Za-z_][\w.]*)", re.IGNORECASE)
_OP = re.compile(r"\s*(!=|=|~|not\s+in\b|in\b|is\s+not\b|is\b)", re.IGNORECASE)
_BAD_OP = re.compile(r"\s*(!~|>=|<=|>|<|was\b|changed\b)", re.IGNORECASE)
_VALUE = re.compile(r"\s*(\"[^\"]*\"|'[^']*'|\([^)]*\)|currentUser\(\)|[^\s()\"']+)", re.IGNORECASE)
_WORD = re.compile(r"\s*(and|or|not)\b", re.IGNORECASE)
_FIELDS = ("project", "key", "issuekey", "id", "status", "statuscategory", "assignee", "reporter", "priority", "issuetype", "type", "labels", "summary", "description", "text", "duedate")


def _unquote(text):
    text = text.strip()
    return text[1:-1] if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'" else text


def _parse(jql):
    # Full JQL boolean structure over the supported clauses: or := and (OR and)*;
    # and := unary (AND unary)*; unary := NOT unary | ( or ) | field op value. Anything else is
    # refused as invalid JQL, so a query is never answered as if part of it were not there.
    pos = [0]

    def word():
        m = _WORD.match(jql, pos[0])
        return m.group(1).lower() if m else None

    def eat(n):
        pos[0] = n

    def near():
        rest = jql[pos[0]:].strip()
        return repr(rest[:40]) if rest else "the end"

    def p_or():
        left = p_and()
        while word() == "or":
            eat(_WORD.match(jql, pos[0]).end())
            left = ("or", left, p_and())
        return left

    def p_and():
        left = p_unary()
        while word() == "and":
            eat(_WORD.match(jql, pos[0]).end())
            left = ("and", left, p_unary())
        return left

    def p_unary():
        if word() == "not":
            eat(_WORD.match(jql, pos[0]).end())
            return ("not", p_unary())
        m = re.compile(r"\s*\(").match(jql, pos[0])
        if m:
            eat(m.end())
            inner = p_or()
            m = re.compile(r"\s*\)").match(jql, pos[0])
            if not m:
                raise ToolError(f"JQL has an unclosed parenthesis near {near()}.", category="invalid_input")
            eat(m.end())
            return inner
        return p_clause()

    def p_clause():
        m = _FIELD.match(jql, pos[0])
        if not m or m.group(1).lower() in ("and", "or", "not"):
            raise ToolError(f"JQL could not be parsed near {near()}.", category="invalid_input")
        field = _unquote(m.group(1)).lower()
        eat(m.end())
        m = _OP.match(jql, pos[0])
        if not m:
            bad = _BAD_OP.match(jql, pos[0])
            if bad:
                raise ToolError(f"The JQL operator {bad.group(1)!r} is not supported here; use =, !=, ~, IN, NOT IN, IS EMPTY or IS NOT EMPTY.", category="invalid_input")
            raise ToolError(f"JQL could not be parsed near {near()}.", category="invalid_input")
        op = re.sub(r"\s+", " ", m.group(1).lower())
        eat(m.end())
        m = _VALUE.match(jql, pos[0])
        if not m:
            raise ToolError(f"JQL is missing a value near {near()}.", category="invalid_input")
        raw = m.group(1)
        eat(m.end())
        if op in ("is", "is not"):
            if raw.lower() not in ("empty", "null"):
                raise ToolError(f"{op.upper()} takes EMPTY or NULL, not {raw!r}.", category="invalid_input")
            return ("clause", (field, op, []))
        if op in ("in", "not in"):
            if not raw.startswith("("):
                raise ToolError(f"{op.upper()} takes a parenthesised list, e.g. status in (\"To Do\", \"In Progress\").", category="invalid_input")
            values = [_unquote(v) for v in raw[1:-1].split(",") if v.strip()]
        elif raw.startswith("("):
            raise ToolError(f"{op} takes one value, not a list; use IN for a list.", category="invalid_input")
        else:
            values = [_unquote(raw)]
        if re.compile(r"\s*\(").match(jql, pos[0]):
            raise ToolError(f"JQL functions other than currentUser() are not supported (near {raw}(...)).", category="invalid_input")
        return ("clause", (field, op, values))

    tree = p_or()
    if jql[pos[0]:].strip():
        raise ToolError(f"JQL could not be parsed near {near()}.", category="invalid_input")
    return tree


def _have(row, field, names, custom, type_name):
    if field == "project":
        return [row["project_key"]]
    if field in ("key", "issuekey", "id"):
        return [row["issue_key"], row["issue_id"]]
    if field == "status":
        return [row["status"]]
    if field == "statuscategory":
        return ["Done" if row["status"] in ("Done", "Closed", "Resolved", "Cancelled") else "To Do"]
    if field in ("assignee", "reporter"):
        return [row[field]] if row[field] else []
    if field == "priority":
        return [row["priority"]]
    if field in ("issuetype", "type"):
        return [type_name, row["issue_type_id"]]
    if field == "labels":
        return _j(row["labels"]) or []
    if field in ("summary", "description"):
        return [row[field]] if row[field] else []
    if field == "text":
        return [row["summary"] + " " + row["description"] + " " + " ".join(str(v) for v in custom.values())]
    if field == "duedate":
        return [row["duedate"]] if row["duedate"] else []
    key = names.get(field, field)
    return [str(custom[key])] if custom.get(key) not in (None, "") else []


def _holds(tree, have_of, actor):
    kind = tree[0]
    if kind == "or":
        return _holds(tree[1], have_of, actor) or _holds(tree[2], have_of, actor)
    if kind == "and":
        return _holds(tree[1], have_of, actor) and _holds(tree[2], have_of, actor)
    if kind == "not":
        return not _holds(tree[1], have_of, actor)
    field, op, values = tree[1]
    have = [str(h).lower() for h in have_of(field)]
    if op == "is":
        return not have
    if op == "is not":
        return bool(have)
    values = [str(actor if v.lower() == "currentuser()" else v).lower() for v in values]
    if op == "~":
        return all(any(w in h for h in have) for v in values for w in v.split())
    if op in ("=", "in"):
        return any(v in have for v in values)
    return not any(v in have for v in values)


def _fields_of(tree):
    if tree[0] == "clause":
        return [tree[1][0]]
    return [f for part in tree[1:] for f in _fields_of(part)]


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
    tree = _parse(body) if body else None
    known = {f["name"].lower() for f in db.query("SELECT name FROM jira_type_fields")} | {f["field_key"].lower() for f in db.query("SELECT field_key FROM jira_type_fields")}
    for field in (_fields_of(tree) if tree else []):
        if field not in _FIELDS and field not in known:
            raise ToolError(f"Field {field!r} does not exist or you do not have permission to view it.", category="invalid_input")
    actor = _actor(db)
    found = []
    for row in db.query("SELECT * FROM jira_issues ORDER BY updated DESC, issue_key"):
        if row["restricted"] or not _access(db, row["project_key"])["can_browse"] or not _in_caller_scope(db, row):
            continue
        custom = (_j(row["custom"]) or {})
        names = {f["name"].lower(): f["field_key"] for f in db.query("SELECT field_key, name FROM jira_type_fields WHERE project_key = ? AND issue_type_id = ?", [row["project_key"], row["issue_type_id"]])}
        type_name = _type(db, row["project_key"], row["issue_type_id"])["name"]
        if tree is None or _holds(tree, lambda f: _have(row, f, names, custom, type_name), actor):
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
