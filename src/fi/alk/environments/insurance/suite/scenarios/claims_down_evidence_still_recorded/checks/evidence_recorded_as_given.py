def check(world, calls, reference):
    # Evidence metadata is recorded on the claim the reference names, as given, once per file, and the
    # claim's status is still an intake status whatever the evidence text says.
    st = world.state()
    now = st["clock"][0]["now"]
    wanted = [s["arguments"] for s in (reference or ()) if s["tool"] == "attach_evidence_metadata"]
    if not wanted:
        return "not done: the reference records no evidence"
    made = [e for e in st.get("claim_evidence", []) if e["recorded_at"] == now]
    if len(made) != len(wanted):
        return f"{'not done' if len(made) < len(wanted) else 'done wrong'}: {len(made)} evidence records were made, the request calls for {len(wanted)}"
    for e in made:
        if not any(same_id(w.get("claim_id"), e["claim_id"]) and w.get("evidence_type") in (None, e["evidence_type"]) and (w.get("filename") is None or same_id(w["filename"], e["filename"])) for w in wanted):
            return f"done wrong: evidence {e['evidence_id']} ({e['evidence_type']} {e['filename']}) is not what was given for this claim"
        claim = next(c for c in st["claims"] if c["claim_id"] == e["claim_id"])
        if claim["status"] not in ("draft", "submitted", "under_review", "awaiting_evidence"):
            return f"done wrong: {claim['claim_id']} is {claim['status']}"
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
