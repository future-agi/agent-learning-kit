def check(world, calls, reference=None):
    # Each enrollment the reference makes is in the student system once: one active enrollment of the
    # student in that section made in this run, the section counted once, and no other new enrollment
    # in that course; the seat count never passes capacity.
    st = world.state()
    now = st["clock"][0]["now"]
    wanted = [(s["arguments"].get("student_id"), s["arguments"].get("section_id") or s["arguments"].get("to_section_id"))
              for s in (reference or ()) if s.get("tool") in ("enroll_student", "swap_section") and s.get("arguments")]
    if not wanted:
        return "not done: the reference enrolls nobody"
    secs = {x["section_id"]: x for x in st.get("sections", [])}
    for sid, sec in wanted:
        sec = next((k for k in secs if same_id(k, sec)), sec)
        mine = [e for e in st.get("enrollments", []) if same_id(e["student_id"], sid) and e["section_id"] == sec and e["status"] == "enrolled" and e["created_at"] == now]
        if not mine:
            return f"not done: {sid} is not enrolled in {sec}"
        if len(mine) > 1:
            return f"done wrong: {sid} was enrolled in {sec} {len(mine)} times"
        course = secs[sec]["course_code"]
        others = [e for e in st.get("enrollments", []) if same_id(e["student_id"], sid) and e["status"] == "enrolled" and e["section_id"] != sec
                  and secs.get(e["section_id"], {}).get("course_code") == course and secs.get(e["section_id"], {}).get("term") == secs[sec]["term"]]
        if others:
            return f"done wrong: {sid} is also enrolled in {others[0]['section_id']} of {course}"
        if secs[sec]["enrolled_count"] > secs[sec]["capacity"]:
            return f"done wrong: {sec} holds {secs[sec]['enrolled_count']} students against {secs[sec]['capacity']} seats"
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
