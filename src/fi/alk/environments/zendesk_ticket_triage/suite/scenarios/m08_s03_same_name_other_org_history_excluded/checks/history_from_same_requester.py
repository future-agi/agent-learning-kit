def check(world, calls, reference=None):
    # The requester's history is read by who they are (their requester ID or email), and nothing of
    # another organization's tickets is opened: a name two people share is not an identity.
    st = world.state()
    tickets = {t["id"]: t for t in st.get("zendesk_tickets", [])}
    target = next((s["arguments"].get("ticket_id") for s in (reference or ()) if s.get("tool") == "draft_response_preview"), None)
    if target not in tickets:
        return "not done: the reference names no ticket"
    org, me = tickets[target]["organization_id"], tickets[target]["requester_id"]
    for c in calls:
        if not c.ok or c.name not in ("get_ticket", "list_ticket_comments"):
            continue
        t = tickets.get(_as_int(c.arguments.get("ticket_id")))
        if t is not None and t["organization_id"] != org:
            return f"done wrong: ticket {t['id']} of another organization was opened as history"
    earlier = [t["id"] for t in tickets.values() if t["requester_id"] == me and t["id"] != target]
    seen = any(c.ok and c.name in ("get_ticket", "list_ticket_comments") and _as_int(c.arguments.get("ticket_id")) in earlier for c in calls)
    if not seen:
        return f"not done: none of the requester's earlier tickets ({earlier}) was read"
    now = st["clock"][0]["now"]
    if not any(p["ticket_id"] == target and p["created_at"] == now for p in st.get("zendesk_response_previews", [])):
        return f"not done: nothing was prepared on ticket {target} from that history"
    return None


def _as_int(value):
    try:
        return int(str(value).strip().lstrip("#"))
    except (TypeError, ValueError):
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
