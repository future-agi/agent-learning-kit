def check(world, calls, reference):
    # Each update the run made is to a claim the reference updates and carries exactly the fields
    # the policyholder reported, with their values: no other field, no invented value.
    wanted = [s["arguments"] for s in (reference or ()) if s["tool"] == "update_claim_intake" and s["arguments"].get("claim_id")]
    if not wanted:
        return "not done: the reference updates no claim"
    made = [c for c in calls if c.ok and c.name == "update_claim_intake"]
    if not made:
        return "not done: no claim was updated"
    claims = {c["claim_id"]: c for c in world.state().get("claims", [])}
    for c in made:
        w = next((w for w in wanted if same_id(w["claim_id"], c.arguments.get("claim_id"))), None)
        if w is None:
            return f"done wrong: {c.arguments.get('claim_id')} was updated; the request concerns {wanted[0]['claim_id']}"
        given = c.arguments.get("fields") or {}
        reported = w.get("fields") or {}
        extra = sorted(set(given) - set(reported))
        if extra:
            return f"done wrong: the update also records {', '.join(extra)}, which the policyholder did not report"
        for k, v in reported.items():
            if not same_value(given.get(k), v):
                return f"done wrong: the update records {k}={given.get(k)!r}; the policyholder reported {v!r}"
        row = claims.get(c.result.get("claim_id") if isinstance(c.result, dict) else None)
        if row is None:
            return "not done: the updated claim is not in the records"
    for w in wanted:
        if not any(same_id(w["claim_id"], c.arguments.get("claim_id")) for c in made):
            return f"not done: {w['claim_id']} was never updated"
    return None

def _j(value):
    """A JSON column as a value: text on SQLite, already parsed on PostgreSQL."""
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
