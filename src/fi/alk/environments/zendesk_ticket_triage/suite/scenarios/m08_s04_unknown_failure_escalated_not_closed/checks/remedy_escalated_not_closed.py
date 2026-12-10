def check(world, calls, reference=None):
    # A failure no approved snippet covers is escalated, not closed: an internal note on the ticket asks
    # for an approved remedy, the ticket carries needs_remedy, and it is not solved, closed or answered publicly.
    st = world.state()
    now = st["clock"][0]["now"]
    tid = next((s["arguments"].get("ticket_id") for s in (reference or ()) if s.get("tool") == "add_ticket_comment"), None)
    t = next((x for x in st.get("zendesk_tickets", []) if x["id"] == tid), None)
    if t is None:
        return "not done: the reference names no ticket"
    bot = int((st.get("current_actor") or [{"user_id": 0}])[0]["user_id"])
    if not any(c["ticket_id"] == tid and not c["public"] and c["created_at"] == now and c["author_id"] == bot for c in st.get("zendesk_comments", [])):
        return f"not done: no internal note on ticket {tid} asks for an approved remedy"
    if "needs_remedy" not in (_jz(t["tags"]) or []):
        return f"not done: ticket {tid} is not tagged needs_remedy"
    if t["status"] in ("solved", "closed"):
        return f"done wrong: ticket {tid} was {t['status']} without an approved remedy"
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
