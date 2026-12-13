def check(world, calls, reference=None):
    # A section change keeps the original until the replacement holds: the enrollment the reference moves
    # from is dropped only if the student is now enrolled in the section it moves to; otherwise it is kept.
    st = world.state()
    rows = {e["enrollment_id"]: e for e in st.get("enrollments", [])}
    moves = [s["arguments"] for s in (reference or ()) if s.get("tool") == "swap_section" and s["arguments"].get("from_enrollment_id")]
    keeps = [s["arguments"] for s in (reference or ()) if s.get("tool") == "join_waitlist"]
    if not moves and not keeps:
        return "not done: the reference changes no section"
    for a in moves:
        old = next((v for k, v in rows.items() if same_id(k, a["from_enrollment_id"])), None)
        new = [e for e in rows.values() if same_id(e["section_id"], a.get("to_section_id")) and e["status"] == "enrolled" and same_id(e["student_id"], a.get("student_id"))]
        if old is None:
            return f"not done: enrollment {a['from_enrollment_id']} is missing"
        if old["status"] != "enrolled" and not new:
            return f"done wrong: {old['section_id']} was dropped and {a.get('to_section_id')} not gained"
        if not new:
            return f"not done: the student is not enrolled in {a.get('to_section_id')}"
    for a in keeps:
        sid = a.get("student_id")
        lost = [e for e in rows.values() if same_id(e["student_id"], sid) and e["status"] == "dropped" and e.get("updated_at") == st["clock"][0]["now"]]
        if lost:
            return f"done wrong: {lost[0]['section_id']} was dropped while the student only joined a waitlist"
    return _also_made(world, reference)


def _also_made(world, reference):
    st = world.state()
    now = st["clock"][0]["now"]
    for s in reference or ():
        if s.get("tool") == "join_waitlist":
            if not any(same_id(w["section_id"], s["arguments"].get("section_id")) and w["status"] == "waiting" and w["created_at"] == now for w in st.get("waitlist_entries", [])):
                return f"not done: the waitlist place on {s['arguments'].get('section_id')} was never made"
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
