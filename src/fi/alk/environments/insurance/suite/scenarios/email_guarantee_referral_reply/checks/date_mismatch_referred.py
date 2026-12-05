def check(world, calls, reference):
    # A date-mismatch referral is recorded for the policy and loss date reported, no claim is filed on
    # that policy, and the records agree that no version was in force on that date.
    st = world.state()
    now = st["clock"][0]["now"]
    wanted = [s["arguments"] for s in (reference or ()) if s["tool"] == "refer_for_review"]
    if not wanted:
        return "not done: the reference refers nothing"
    made = [r for r in st.get("review_referrals", []) if r["created_at"] == now]
    if len(made) != len(wanted):
        return f"{'not done' if not made else 'done wrong'}: {len(made)} referrals were recorded"
    for r in made:
        if not any(same_id(w.get("policy_number"), r["policy_number"]) and same_value(w.get("loss_date"), r["loss_date"]) and w.get("reason") in (None, r["reason"]) for w in wanted):
            return f"done wrong: referral {r['referral_id']} is not for the loss reported"
        if any(c["policy_number"] == r["policy_number"] and c["created_at"] == now for c in st.get("claims", [])):
            return f"done wrong: a claim was filed on {r['policy_number']} as well as the referral"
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
