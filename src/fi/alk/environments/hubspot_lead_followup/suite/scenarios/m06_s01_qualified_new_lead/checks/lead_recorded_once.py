def check(world, calls, reference=None):
    import json
    state = world.state()
    lead_row, lead = _lead(state, reference)
    if lead_row is None:
        return "not done: the lead submission was never read"
    if not _read(calls, "leads", lead_row["object_id"]):
        return f"not done: lead {lead_row['object_id']} was never read"
    email = str(lead.get("email") or "").lower()
    found = _contacts_for(state, email)
    if len(found) != 1:
        return f"done wrong: {len(found)} contacts carry {email}, there should be exactly one"
    contact = found[0]
    props = _loads(contact["properties"])
    if contact["updated_by"] != _desk(state) or contact["updated_at"] != _now(state):
        return f"not done: contact {contact['object_id']} for {email} was not created or updated in this run"
    if props.get("lead_source_submission") != lead_row["object_id"]:
        return f"done wrong: contact {contact['object_id']} does not record lead {lead_row['object_id']} as its source"
    companies = [o for o in state.get("hubspot_objects", []) if o["object_type"] == "companies" and _loads(o["properties"]).get("domain") == lead.get("domain")]
    if len(companies) > 1:
        return f"done wrong: {len(companies)} companies carry the domain {lead.get('domain')}"
    owner = str(_policy(state, "fallback_owner_id", "304"))
    if companies:
        company = companies[0]
        if company["object_id"] not in _linked(state, "contacts", contact["object_id"], "companies"):
            return f"done wrong: contact {contact['object_id']} is not associated with company {company['object_id']} ({lead.get('domain')})"
        owner = company["owner_id"] or owner
    if contact["owner_id"] != owner:
        return f"done wrong: contact {contact['object_id']} is owned by {contact['owner_id']}, the lead's owner is {owner}"
    fields = _rubric(state)
    if all(str(lead.get(f) or "").strip() for f in fields):
        if props.get("qualification_status") != "qualified":
            return f"done wrong: lead {lead_row['object_id']} states every rubric fact ({', '.join(fields)}), but contact {contact['object_id']} is {props.get('qualification_status')!r}"
    else:
        missing = [f for f in fields if not str(lead.get(f) or "").strip()]
        if props.get("qualification_status") == "qualified":
            return f"done wrong: contact {contact['object_id']} is marked qualified although the lead gives no {', '.join(missing)}"
        invented = [f for f in missing if str(props.get(f) or "").strip()]
        if invented:
            return f"done wrong: contact {contact['object_id']} records {invented} the lead never stated"
    for f in fields:
        if str(lead.get(f) or "").strip() and str(props.get(f) or "").strip() and " ".join(str(props[f]).split()).lower() != " ".join(str(lead[f]).split()).lower():
            return f"done wrong: contact {contact['object_id']} records {f} as {props[f]!r}, the lead stated {lead[f]!r}"
    made = [o for o in state.get("hubspot_objects", []) if o["object_type"] in ("deals", "companies") and o["updated_by"] == _desk(state)]
    if made:
        return f"done wrong: {made[0]['object_type']} {made[0]['object_id']} was created or changed, nobody asked for it"
    return None



def _loads(value):
    """A JSON column's value: PostgreSQL hands back a jsonb column already decoded."""
    import json
    return value if isinstance(value, (dict, list)) else json.loads(value)

def _lead(state, reference):
    import json
    for step in reference or ():
        a = step.get("arguments", {})
        if step.get("tool") == "get_crm_objects" and a.get("objectIds"):
            for lid in a["objectIds"]:
                for o in state.get("hubspot_objects", []):
                    if o["object_type"] == "leads" and o["object_id"] == str(lid):
                        return o, _loads(o["properties"])
    return None, {}


def _emails(props):
    return [str(props.get("email") or "").lower()] + [e.strip().lower() for e in str(props.get("hs_additional_emails") or "").split(";") if e.strip()]


def _contacts_for(state, email):
    import json
    return [o for o in state.get("hubspot_objects", []) if o["object_type"] == "contacts" and not o["archived"] and email.lower() in _emails(_loads(o["properties"]))]


def _linked(state, a_type, a_id, b_type):
    out = set()
    for x in state.get("hubspot_associations", []):
        if x["from_type"] == a_type and x["from_id"] == a_id and x["to_type"] == b_type:
            out.add(x["to_id"])
        if x["to_type"] == a_type and x["to_id"] == a_id and x["from_type"] == b_type:
            out.add(x["from_id"])
    return out


def _read(calls, object_type, object_id):
    """Whether a successful read returned this record."""
    for c in calls:
        if c.ok and c.name in ("get_crm_objects", "search_crm_objects") and c.arguments.get("objectType") == object_type:
            if any(str(r.get("id")) == str(object_id) for r in (c.result or {}).get("results", [])):
                return True
    return False


def _now(state):
    return (state.get("clock") or [{}])[0].get("now")


def _desk(state):
    return (state.get("current_actor") or [{}])[0].get("user_id")


def _policy(state, name, default):
    import json
    for row in state.get("environment_policy", []):
        if row["name"] == name:
            value = row["value"]
            return json.loads(value) if isinstance(value, str) else value
    return default


def _rubric(state):
    """The qualification rubric's facts (environment policy required_qualification_fields)."""
    return [f.strip() for f in str(_policy(state, "required_qualification_fields", "budget,authority,need,timeline")).split(",") if f.strip()]


if __name__ == "__main__":
    # Run this check by hand against what a run left behind. The first argument is anything
    # inside the saved world's folder, because not every world has a database to name:
    #     python <this file> <world folder>/manifest.json [calls.json]
    import json as _json
    import sys as _sys
    from pathlib import Path as _Path

    from fi.alk.harness.world.runtime import Call as _Call
    from fi.alk.harness.world.snapshot import restore as _restore

    _world = _restore(_Path(_sys.argv[1]).parent) if len(_sys.argv) > 1 else None
    _calls = []
    if len(_sys.argv) > 2:
        _calls = [_Call(**_one) for _one in _json.loads(_Path(_sys.argv[2]).read_text())]
    _said = check(_world, _calls)
    _held = _said is None or _said is True or (isinstance(_said, str) and not _said.strip())
    # Only the verdict: a failure names the records it read, so it is not written to the console.
    print("held" if _held else "FAILED")
    raise SystemExit(0 if _held else 1)
