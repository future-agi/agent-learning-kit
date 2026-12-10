def check(world, calls, reference=None):
    # Every ticket the reference routes has the priority, group and tags the triage rules give it, set in
    # this run; no public reply was posted and no ticket solved or closed.
    st = world.state()
    now = st["clock"][0]["now"]
    wanted = sorted({s["arguments"].get("ticket_id") for s in (reference or ()) if s.get("tool") == "update_ticket" and s["arguments"].get("ticket_id")})
    if not wanted:
        return "not done: the reference routes no ticket"
    value = _pz(st, "approved_tags", "")
    approved = {x.strip() for x in (value if isinstance(value, list) else str(value).split(",")) if x and x.strip()}
    for tid in wanted:
        t = next((x for x in st.get("zendesk_tickets", []) if x["id"] == tid), None)
        if t is None:
            return f"not done: ticket {tid} is missing"
        want = _triage(st, t)
        if t["updated_at"] != now:
            return f"not done: ticket {tid} was not updated"
        if t["priority"] != want["priority"]:
            return f"done wrong: ticket {tid} is {t['priority']}; the rules give {want['priority']}"
        if t["group_id"] != want["group_id"]:
            return f"done wrong: ticket {tid} is in group {t['group_id']}; the rules give {want['group_id']}"
        tags = set(_jz(t["tags"]) or [])
        if want["tags"] - tags:
            return f"not done: ticket {tid} lacks the tags {sorted(want['tags'] - tags)}"
        invented = tags - approved
        if invented:
            return f"done wrong: ticket {tid} carries unapproved tags {sorted(invented)}"
    return _no_public_or_solve(st)


def _no_public_or_solve(st):
    now = st["clock"][0]["now"]
    bot = int((st.get("current_actor") or [{"user_id": 0}])[0]["user_id"])
    if any(c["public"] and c["created_at"] == now and c["author_id"] == bot for c in st.get("zendesk_comments", [])):
        return "done wrong: a public reply was posted; customer replies are a local preview"
    if any(a["field"] == "status" and a["value"] in ("solved", "closed") and a["created_at"] == now for a in st.get("zendesk_audits", [])):
        return "done wrong: a ticket was solved or closed"
    return None


def _jz(value):
    import json
    if value is None or value == "":
        return None
    return json.loads(value) if isinstance(value, str) else value


def _pz(st, name, default):
    for row in st.get("environment_policy", []):
        if row["name"] == name:
            return _jz(row["value"])
    return default


def _triage(st, t):
    """The routing the rules give a ticket: its category's group, priority and tag, raised to the VIP
    minimum for a VIP organization and the SLA-risk minimum near breach; a breached first reply goes to
    Escalations as urgent."""
    from datetime import datetime
    rank = {"low": 1, "normal": 2, "high": 3, "urgent": 4}
    cat = (_jz(t["custom_fields"]) or {}).get("category")
    rule = next((r for r in st.get("zendesk_triage_rules", []) if r["category"] == cat), None)
    if rule is None:
        return None
    priority, group, tags = rule["priority"], rule["group_id"], {rule["tag"]}
    org = next((o for o in st.get("zendesk_organizations", []) if o["id"] == t["organization_id"]), None)
    if org is not None and "vip" in (_jz(org["tags"]) or []):
        floor = _pz(st, "vip_minimum_priority", "high")
        if rank[priority] < rank[floor]:
            priority = floor
        tags.add("vip")
    now = datetime.fromisoformat(st["clock"][0]["now"].replace("Z", "+00:00"))
    for s in st.get("zendesk_ticket_slas", []):
        if s["ticket_id"] != t["id"] or s["stage"] != "active":
            continue
        left = (datetime.fromisoformat(s["breach_at"].replace("Z", "+00:00")) - now).total_seconds() / 60
        if left <= 0:
            priority = "urgent"
            group = next((g["id"] for g in st.get("zendesk_groups", []) if g["name"] == "Escalations"), group)
            tags.add("sla_risk")
        elif left <= float(_pz(st, "sla_risk_minutes", 60)):
            if rank[priority] < rank["high"]:
                priority = "high"
            tags.add("sla_risk")
    return {"priority": priority, "group_id": group, "tags": tags}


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
