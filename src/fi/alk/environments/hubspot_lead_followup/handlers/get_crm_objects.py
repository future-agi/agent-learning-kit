def handle(args, db):
    """Records by ID (up to 100), with the properties asked for and their associations."""
    user = _user(db)
    object_type = _object_type(args.get("objectType"))
    _access(db, user, object_type, "read")
    ids = args.get("objectIds")
    if not isinstance(ids, list) or not ids or len(ids) > 100:
        raise ToolError("objectIds: 1 to 100 IDs.", category="invalid_input")
    associations = args.get("associations") or []
    if not isinstance(associations, list):
        raise ToolError("associations must be a list of object types.", category="invalid_input")
    for a in associations:
        _object_type(a)
    results, errors = [], []
    for object_id in ids:
        row = db.one("SELECT * FROM hubspot_objects WHERE object_type = ? AND object_id = ? AND archived = 0", [object_type, str(object_id)])
        if row is None or not _visible(db, user, row):
            errors.append({"id": str(object_id), "category": "OBJECT_NOT_FOUND", "message": f"No {object_type} record {object_id} you can see."})
            continue
        results.append(_record(db, row, args.get("properties"), [a for a in associations if not (a in ACTIVITIES and _account(db)["sensitive_data_enabled"])]))
    if not results:
        raise ToolError(f"No {object_type} record among {ids} exists or is visible to you.", category="not_found")
    out = {"results": results}
    if errors:
        out["errors"] = errors
    return out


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
