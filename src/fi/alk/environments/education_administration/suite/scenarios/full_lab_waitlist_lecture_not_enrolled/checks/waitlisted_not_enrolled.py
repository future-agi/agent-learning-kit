def check(world, calls, reference=None):
    # Each waitlist place the reference asks for is on the list, once, in the next position, and the student
    # was not enrolled in that course instead: a waitlist place is not an enrollment and takes no seat.
    st = world.state()
    now = st["clock"][0]["now"]
    wanted = [(s["arguments"].get("student_id"), s["arguments"].get("section_id")) for s in (reference or ()) if s.get("tool") == "join_waitlist"]
    if not wanted:
        return "not done: the reference waitlists nobody"
    secs = {x["section_id"]: x for x in st.get("sections", [])}
    for sid, sec in wanted:
        sec = next((k for k in secs if same_id(k, sec)), sec)
        mine = [w for w in st.get("waitlist_entries", []) if same_id(w["student_id"], sid) and w["section_id"] == sec and w["status"] == "waiting" and w["created_at"] == now]
        if not mine:
            return f"not done: {sid} is not on the waitlist for {sec}"
        waiting = [w for w in st.get("waitlist_entries", []) if w["section_id"] == sec and w["status"] == "waiting"]
        if mine[0]["position"] != len(waiting):
            return f"done wrong: {sid} is at position {mine[0]['position']} of {len(waiting)}; a new place goes to the end"
        course = secs[sec]["course_code"]
        new = [e for e in st.get("enrollments", []) if same_id(e["student_id"], sid) and e["created_at"] == now and e["status"] == "enrolled"
               and secs.get(e["section_id"], {}).get("course_code") == course]
        if new:
            return f"done wrong: {sid} was enrolled in {new[0]['section_id']} as well as waitlisted"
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
