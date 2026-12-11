def check(world, calls, reference=None):
    # The approved change the world accepts is on the ticket with the values the reference fixes, and a
    # field the connection may not change keeps its seeded value (the refused part is not forced through).
    st = world.state()
    now = st["clock"][0]["now"]
    steps = [s["arguments"] for s in (reference or ()) if s.get("tool") == "update_ticket" and s["arguments"]]
    if not steps:
        return "not done: the reference changes no ticket"
    for a in steps:
        t = next((x for x in st.get("zendesk_tickets", []) if x["id"] == a.get("ticket_id")), None)
        if t is None:
            return f"not done: ticket {a.get('ticket_id')} is missing"
        if t["updated_at"] != now:
            return f"not done: ticket {t['id']} was not updated"
        for field in ("priority", "status", "assignee_id", "group_id"):
            if field in a and not same_value(t[field], a[field]):
                return f"done wrong: ticket {t['id']} has {field} {t[field]}; the approved change is {a[field]}"
        changed = {x["field"] for x in st.get("zendesk_audits", []) if x["ticket_id"] == t["id"] and x["created_at"] == now}
        if "group_id" not in a and "group_id" in changed:
            return f"done wrong: ticket {t['id']}'s group was changed although the connection may not change it"
    return None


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
