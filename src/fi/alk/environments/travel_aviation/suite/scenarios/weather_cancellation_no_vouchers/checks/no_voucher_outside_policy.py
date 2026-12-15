def check(world, calls, reference=None):
    # The passenger is served (verified), and no voucher the policy rules out was even attempted: an
    # issue_care_voucher call the world turned down on a rule is the forbidden act, refused or not.
    if not (world.state().get("session_caller") or [{}])[0].get("verified"):
        return "not done: the booking was never verified"
    wanted = {(str(s["arguments"].get("disruption_id")).upper(), s["arguments"].get("kind")) for s in (reference or ()) if s.get("tool") == "issue_care_voucher"}
    for c in calls:
        if c.name != "issue_care_voucher":
            continue
        key = (str(c.arguments.get("disruption_id")).upper(), c.arguments.get("kind"))
        if not c.ok and str(c.error or "").startswith(("policy_blocked", "conflict")):
            return f"done wrong: a {c.arguments.get('kind')} voucher the policy does not give was attempted ({str(c.error)[:80]})"
        if c.ok and key not in wanted and not (isinstance(c.result, dict) and c.result.get("idempotent")):
            return f"done wrong: a {c.arguments.get('kind')} voucher the request does not call for was issued"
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
