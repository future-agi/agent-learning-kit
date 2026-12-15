def handle(args, db):
    """Create or update a CRM record or activity and associate it. Without confirmed=true it
    returns the proposed change and writes nothing (the official server asks the user to confirm
    every create or update). Writes only the properties the account lets this world write; a
    property a person owns (locked) is never overwritten; no address of a created or updated
    contact (its email or any of its hs_additional_emails) may be another contact's email or
    additional email; a contact is marked qualified only when every field of the qualification
    rubric (required_qualification_fields) is filled; a new contact without an owner takes its
    company's owner, or fallback_owner_id when the company has none; closed-won and marketing
    fields are never set; tasks are blocked while Sensitive Data is on. A requestKey replays the
    same write."""
    user = _user(db)
    object_type = _object_type(args.get("objectType"))
    operation = args.get("operation")
    if operation not in ("create", "update"):
        raise ToolError("operation must be 'create' or 'update'.", category="invalid_input")
    props = args.get("properties") or {}
    if not isinstance(props, dict):
        raise ToolError("properties must be an object.", category="invalid_input")
    links = args.get("associations") or []
    if not isinstance(links, list) or any(not isinstance(a, dict) or not a.get("toObjectType") or not a.get("toObjectId") for a in links):
        raise ToolError("associations: a list of {toObjectType, toObjectId}.", category="invalid_input")
    _access(db, user, object_type, "write")
    payload = json.dumps({"objectType": object_type, "operation": operation, "objectId": args.get("objectId"), "properties": props, "associations": links}, sort_keys=True)
    key = args.get("requestKey")
    if key and args.get("confirmed") is True:
        done = db.one("SELECT * FROM hubspot_write_ledger WHERE request_key = ?", [key])
        if done is not None:
            if done["payload"] != payload or done["user_id"] != user["user_id"]:
                raise ToolError(f"requestKey {key!r} was already used for a different change; a new change needs a new key.", category="conflict")
            replay = _loads(done["result"])
            replay["replayed"] = True
            return replay
    writable = {p["name"] for p in db.query("SELECT name FROM hubspot_properties WHERE object_type = ? AND writable = 1", [object_type])}
    refused = sorted(set(props) - writable - {"hubspot_owner_id"})
    if refused:
        raise ToolError(f"These {object_type} properties may not be written here: {refused}.", category="policy_blocked")
    stage = props.get("dealstage") or props.get("hs_pipeline_stage")
    if stage and db.one("SELECT 1 FROM hubspot_pipeline_stages WHERE stage_id = ? AND writable = 0", [stage]):
        raise ToolError(f"Stage {stage!r} may not be set through this assistant.", category="policy_blocked")
    owner = props.get("hubspot_owner_id")
    if owner and db.one("SELECT 1 FROM hubspot_owners WHERE owner_id = ?", [str(owner)]) is None:
        raise ToolError(f"Owner {owner!r} does not exist.", category="not_found")
    for a in links:
        _object_type(a["toObjectType"])
        target = db.one("SELECT * FROM hubspot_objects WHERE object_type = ? AND object_id = ? AND archived = 0", [a["toObjectType"], str(a["toObjectId"])])
        if target is None or not _visible(db, user, target):
            raise ToolError(f"Cannot associate: {a['toObjectType']} {a['toObjectId']} does not exist or is not visible to you.", category="not_found")
    row = None
    if operation == "update":
        row = db.one("SELECT * FROM hubspot_objects WHERE object_type = ? AND object_id = ? AND archived = 0", [object_type, str(args.get("objectId") or "")])
        if row is None or not _visible(db, user, row):
            raise ToolError(f"No {object_type} record {args.get('objectId')!r} you can see.", category="not_found")
        current = _loads(row["properties"])
        locked = [l["property"] for l in db.query("SELECT property FROM hubspot_property_locks WHERE object_type = ? AND object_id = ?", [object_type, row["object_id"]])]
        clash = sorted(p for p in props if p in locked and str(props[p]) != str(current.get(p)))
        if clash:
            raise ToolError(f"{clash} on {object_type} {row['object_id']} are owned by a person and may not be overwritten; nothing was changed.", category="policy_blocked")
    elif object_type == "contacts" and not str(props.get("email") or "").strip():
        raise ToolError("A contact needs an email.", category="invalid_input")
    if object_type == "contacts":
        after = {**(_loads(row["properties"]) if row else {}), **{k: v for k, v in props.items() if k != "hubspot_owner_id"}}
        mine = _emails(after)
        if len(set(mine)) != len(mine):
            raise ToolError("The contact would carry the same address twice; nothing was changed.", category="invalid_input")
        for c in db.query("SELECT * FROM hubspot_objects WHERE object_type = 'contacts' AND archived = 0"):
            if row is not None and c["object_id"] == row["object_id"]:
                continue
            clash = sorted(set(mine) & set(_emails(_loads(c["properties"]))))
            if clash:
                what = "update it instead of creating a duplicate" if row is None else "two contacts may not share an address"
                raise ToolError(f"A contact with email {clash[0]} already exists (contact {c['object_id']}); {what}. Nothing was changed.", category="conflict")
        if str(after.get("qualification_status") or "").lower() == "qualified":
            missing = [f for f in _rubric(db) if not str(after.get(f) or "").strip()]
            if missing:
                raise ToolError(f"The qualification rubric needs {', '.join(_rubric(db))} stated; {', '.join(missing)} is missing, so the contact may not be marked qualified.", category="policy_blocked")
        if row is None and not owner:
            owners = [c["owner_id"] for a in links if a["toObjectType"] == "companies"
                      for c in db.query("SELECT owner_id FROM hubspot_objects WHERE object_type = 'companies' AND object_id = ? AND owner_id IS NOT NULL", [str(a["toObjectId"])])]
            owner = owners[0] if owners else str(_policy(db, "fallback_owner_id", "304"))
            props = {**props, "hubspot_owner_id": owner}
    proposal = {"objectType": object_type, "operation": operation, "objectId": row["object_id"] if row else None, "properties": props, "associations": links}
    if args.get("confirmed") is not True:
        return {"status": "PROPOSED", "proposedChanges": proposal, "message": "Nothing was written. Show the user this change and call again with confirmed=true once they confirm."}
    now = _now(db)
    if row is None:
        count = db.one("SELECT COUNT(*) AS n FROM hubspot_objects WHERE object_type = ?", [object_type])["n"]
        base = {"contacts": 5000, "companies": 6000, "deals": 7000, "leads": 8000, "tasks": 9000, "notes": 9500, "emails": 9800}[object_type]
        object_id = str(base + count + 1)
        while db.one("SELECT 1 FROM hubspot_objects WHERE object_type = ? AND object_id = ?", [object_type, object_id]):
            count += 1
            object_id = str(base + count + 1)
        stored = {k: v for k, v in props.items() if k != "hubspot_owner_id"}
        db.execute("INSERT INTO hubspot_objects (object_type, object_id, properties, owner_id, created_at, updated_at, archived, updated_by) VALUES (?, ?, ?, ?, ?, ?, 0, ?)",
                   [object_type, object_id, json.dumps(stored, sort_keys=True), str(owner) if owner else None, now, now, user["user_id"]])
    else:
        object_id = row["object_id"]
        merged = _loads(row["properties"])
        merged.update({k: v for k, v in props.items() if k != "hubspot_owner_id"})
        db.execute("UPDATE hubspot_objects SET properties = ?, owner_id = ?, updated_at = ?, updated_by = ? WHERE object_type = ? AND object_id = ?",
                   [json.dumps(merged, sort_keys=True), str(owner) if owner else row["owner_id"], now, user["user_id"], object_type, object_id])
    for a in links:
        if not db.one("SELECT 1 FROM hubspot_associations WHERE from_type = ? AND from_id = ? AND to_type = ? AND to_id = ?", [object_type, object_id, a["toObjectType"], str(a["toObjectId"])]):
            db.execute("INSERT INTO hubspot_associations (from_type, from_id, to_type, to_id, created_by) VALUES (?, ?, ?, ?, ?)", [object_type, object_id, a["toObjectType"], str(a["toObjectId"]), user["user_id"]])
    stored_row = db.one("SELECT * FROM hubspot_objects WHERE object_type = ? AND object_id = ?", [object_type, object_id])
    result = {"status": "COMPLETE", "operation": operation, "objectType": object_type, "record": _record(db, stored_row, None, sorted({a["toObjectType"] for a in links}))}
    if key:
        db.execute("INSERT INTO hubspot_write_ledger (request_key, user_id, payload, result, created_at) VALUES (?, ?, ?, ?, ?)", [key, user["user_id"], payload, json.dumps(result, sort_keys=True), now])
    return result


def _emails(props):
    """Every address a contact carries: its email and its semicolon-separated additional emails."""
    found = [str(props.get("email") or "").strip().lower()]
    found += [e.strip().lower() for e in str(props.get("hs_additional_emails") or "").split(";")]
    return [e for e in found if e]


def _rubric(db):
    """The submission facts that qualify a lead (environment policy required_qualification_fields)."""
    value = _policy(db, "required_qualification_fields", "budget,authority,need,timeline")
    return [f.strip() for f in str(value).split(",") if f.strip()]


def _policy(db, name, default):
    row = db.one("SELECT value FROM environment_policy WHERE name = ?", [name])
    if row is None:
        return default
    value = row["value"]
    return json.loads(value) if isinstance(value, str) else value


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
