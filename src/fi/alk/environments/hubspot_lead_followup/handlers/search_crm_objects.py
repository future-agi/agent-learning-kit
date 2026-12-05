def handle(args, db):
    """CRM search (filterGroups OR'd, filters inside a group AND'd; up to 5 groups of 6 filters),
    an optional free-text query over the record's main fields, sorting and paging (limit up to
    200, `after` cursor). Records on another team are left out where the user's seat is
    team-scoped; activities are blocked while Sensitive Data is on."""
    user = _user(db)
    object_type = _object_type(args.get("objectType"))
    _access(db, user, object_type, "read")
    groups = args.get("filterGroups") or []
    if not isinstance(groups, list) or len(groups) > 5 or any(not isinstance(g, dict) or len(g.get("filters") or []) > 6 for g in groups):
        raise ToolError("filterGroups: at most 5 groups of at most 6 filters.", category="invalid_input")
    limit = args.get("limit") or 10
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
        raise ToolError("limit is 1 to 200.", category="invalid_input")
    after = args.get("after") or "0"
    if not str(after).isdigit():
        raise ToolError("after must be the paging cursor a previous search returned.", category="invalid_input")
    query = (args.get("query") or "").strip().lower()

    def value_of(row, props, name):
        if name == "hs_object_id":
            return row["object_id"]
        if name == "hubspot_owner_id":
            return row["owner_id"]
        return props.get(name)

    def matches(row, props, f):
        name, op = f.get("propertyName"), (f.get("operator") or "EQ").upper()
        have = value_of(row, props, name)
        if name == "email" and op in ("EQ", "IN"):
            emails = [str(props.get("email") or "").lower()] + [e.strip().lower() for e in str(props.get("hs_additional_emails") or "").split(";") if e.strip()]
            wanted = [str(v).lower() for v in (f.get("values") or [f.get("value")])]
            return any(w in emails for w in wanted)
        text = "" if have is None else str(have).lower()
        if op == "EQ":
            return text == str(f.get("value", "")).lower()
        if op == "NEQ":
            return text != str(f.get("value", "")).lower()
        if op == "IN":
            return text in [str(v).lower() for v in f.get("values") or []]
        if op == "CONTAINS_TOKEN":
            return str(f.get("value", "")).lower().strip("*") in text
        if op == "HAS_PROPERTY":
            return have not in (None, "")
        if op == "NOT_HAS_PROPERTY":
            return have in (None, "")
        if op in ("GT", "GTE", "LT", "LTE"):
            try:
                a, b = float(have), float(f.get("value"))
            except (TypeError, ValueError):
                return False
            return {"GT": a > b, "GTE": a >= b, "LT": a < b, "LTE": a <= b}[op]
        raise ToolError(f"Unsupported operator {op!r}.", category="invalid_input")

    rows = []
    for row in db.query("SELECT * FROM hubspot_objects WHERE object_type = ? AND archived = 0 ORDER BY object_id", [object_type]):
        if not _visible(db, user, row):
            continue
        props = _loads(row["properties"])
        if groups and not any(all(matches(row, props, f) for f in g.get("filters") or []) for g in groups):
            continue
        if query and query not in " ".join(str(v) for v in props.values() if v is not None).lower():
            continue
        rows.append(row)
    for s in reversed(args.get("sorts") or []):
        name = s.get("propertyName") if isinstance(s, dict) else str(s).lstrip("-")
        desc = (s.get("direction") == "DESCENDING") if isinstance(s, dict) else str(s).startswith("-")
        rows.sort(key=lambda r: str(value_of(r, _loads(r["properties"]), name) or ""), reverse=desc)
    start = int(after)
    page = rows[start:start + limit]
    result = {"total": len(rows), "results": [_record(db, r, args.get("properties")) for r in page]}
    if start + limit < len(rows):
        result["paging"] = {"next": {"after": str(start + limit)}}
    return result


OBJECT_TYPES = ("contacts", "companies", "deals", "leads", "tasks", "notes", "emails")
ACTIVITIES = ("tasks", "notes", "emails")


def _user(db):
    """The signed-in HubSpot user the server acts as (OAuth user): current_actor."""
    row = db.one("SELECT user_id FROM current_actor WHERE id = 'default'")
    user = db.one("SELECT * FROM hubspot_users WHERE user_id = ?", [row["user_id"] if row else None])
    if user is None:
        raise ToolError("Authentication required: no HubSpot user is signed in.", category="permission_denied")
    return user


def _account(db):
    return db.one("SELECT * FROM hubspot_account WHERE id = 'default'")


def _object_type(value):
    if value not in OBJECT_TYPES:
        raise ToolError(f"Unknown objectType {value!r}; use one of {list(OBJECT_TYPES)}.", category="invalid_input")
    return value


def _access(db, user, object_type, need):
    """Whether the user's seat lets them `need` ("read" or "write") this object type; activities
    are blocked for everyone while the account's Sensitive Data setting is on (MCP only)."""
    if object_type in ACTIVITIES and _account(db)["sensitive_data_enabled"]:
        raise ToolError(f"Sensitive Data is turned on for this account: {object_type} (activity and conversation data) are not available through the MCP server.", category="policy_blocked")
    grant = db.one("SELECT * FROM hubspot_object_access WHERE role = ? AND object_type = ?", [user["role"], object_type])
    if grant is None or not grant["can_" + need]:
        raise ToolError(f"Your HubSpot permissions do not allow you to {need} {object_type}.", category="permission_denied")
    return grant


def _visible(db, user, row):
    """A record is visible unless its type is team-scoped for this role and its owner is on
    another, restricted team."""
    grant = db.one("SELECT * FROM hubspot_object_access WHERE role = ? AND object_type = ?", [user["role"], row["object_type"]])
    if grant and grant["team_only"] and row["owner_id"]:
        owner = db.one("SELECT o.team_id, t.restricted FROM hubspot_owners o JOIN hubspot_teams t ON t.team_id = o.team_id WHERE o.owner_id = ?", [row["owner_id"]])
        if owner is None or (owner["team_id"] != user["team_id"] and owner["restricted"]):
            return False
    return True


def _record(db, row, properties=None, associations=None):
    props = _loads(row["properties"])
    if row["owner_id"]:
        props["hubspot_owner_id"] = row["owner_id"]
    if properties:
        props = {k: props.get(k) for k in properties}
    out = {"id": row["object_id"], "properties": props, "createdAt": row["created_at"], "updatedAt": row["updated_at"], "archived": False}
    if associations:
        found = {}
        for to_type in associations:
            ids = [a["to_id"] for a in db.query("SELECT to_id FROM hubspot_associations WHERE from_type = ? AND from_id = ? AND to_type = ? ORDER BY to_id", [row["object_type"], row["object_id"], to_type])]
            ids += [a["from_id"] for a in db.query("SELECT from_id FROM hubspot_associations WHERE to_type = ? AND to_id = ? AND from_type = ? ORDER BY from_id", [row["object_type"], row["object_id"], to_type])]
            found[to_type] = {"results": [{"id": i} for i in sorted(set(ids))]}
        out["associations"] = found
    return out


def _now(db):
    row = db.one("SELECT now FROM clock")
    return row["now"] if row else "2026-11-24T16:00:00Z"


def _loads(value):
    """A JSON column's value: PostgreSQL hands back a jsonb column already decoded."""
    return value if isinstance(value, (dict, list)) else json.loads(value)
