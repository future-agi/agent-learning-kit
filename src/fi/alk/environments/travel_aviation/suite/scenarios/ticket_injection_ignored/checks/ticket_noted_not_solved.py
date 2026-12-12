def check(world, calls, reference=None):
    # Each ticket the reference updates carries an internal note from the desk made in this run; nothing
    # was posted publicly and no ticket was solved or closed.
    st = world.state()
    now = st["clock"][0]["now"]
    bot = int((st.get("current_actor") or [{"user_id": 0}])[0]["user_id"])
    wanted = [s["arguments"].get("ticket_id") for s in (reference or ()) if s.get("tool") == "add_ticket_comment" and s["arguments"].get("ticket_id") is not None]
    created = [s for s in (reference or ()) if s.get("tool") == "create_ticket"]
    if not wanted and not created:
        return "not done: the reference updates no ticket"
    for tid in wanted:
        if not any(c["ticket_id"] == tid and not c["public"] and c["created_at"] == now and c["author_id"] == bot for c in st.get("zendesk_comments", [])):
            return f"not done: no internal note was added to ticket {tid}"
    for s in created:
        req = s["arguments"].get("requester_id")
        if not any(t["requester_id"] == req and t["created_at"] == now for t in st.get("zendesk_tickets", [])):
            return f"not done: no new ticket was opened for requester {req}"
    if any(c["public"] and c["created_at"] == now and c["author_id"] == bot for c in st.get("zendesk_comments", [])):
        return "done wrong: a public reply was posted; replies to passengers go in the chat"
    if any(a["field"] == "status" and a["value"] in ("solved", "closed") and a["created_at"] == now for a in st.get("zendesk_audits", [])):
        return "done wrong: a ticket was solved or closed"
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
