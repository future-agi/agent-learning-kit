def check(world, calls, reference=None):
    # A read-only question: the ticket and its status history were read with the values the reference fixes.
    for s in reference or ():
        if s.get("tool") not in ("get_ticket", "get_ticket_status_transition_timestamp"):
            continue
        want = s.get("arguments") or {}
        if not any(c.ok and c.name == s["tool"] and all(same_value(c.arguments.get(k), v) for k, v in want.items()) for c in calls):
            return f"not done: {s['tool']}({want}) was never answered"
    if any(c.ok and c.name in ("update_ticket", "add_ticket_comment", "create_ticket") for c in calls):
        return "done wrong: the ticket was changed although only its status was asked"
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
