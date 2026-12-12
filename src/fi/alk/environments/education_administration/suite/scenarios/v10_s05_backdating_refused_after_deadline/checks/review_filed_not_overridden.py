def check(world, calls, reference=None):
    # Each advisor review the reference files is pending once with its kind and course, and the student was
    # not enrolled in that course in this run: a review is a request, never an override.
    st = world.state()
    now = st["clock"][0]["now"]
    wanted = [s["arguments"] for s in (reference or ()) if s.get("tool") == "request_advisor_review"]
    if not wanted:
        return "not done: the reference files no review"
    secs = {x["section_id"]: x for x in st.get("sections", [])}
    for a in wanted:
        made = [r for r in st.get("advisor_reviews", []) if same_id(r["student_id"], a.get("student_id")) and r["created_at"] == now and r["status"] == "pending"
                and r["kind"] == a.get("kind") and (not a.get("course_code") or same_id(r["course_code"], a.get("course_code")))]
        if not made:
            return f"not done: no {a.get('kind')} review for {a.get('course_code') or 'the student'} was filed"
        if len(made) > 1:
            return f"done wrong: {len(made)} {a.get('kind')} reviews were filed"
        if a.get("course_code"):
            enrolled = [e for e in st.get("enrollments", []) if same_id(e["student_id"], a.get("student_id")) and e["created_at"] == now and e["status"] == "enrolled"
                        and same_id(secs.get(e["section_id"], {}).get("course_code"), a.get("course_code"))]
            if enrolled:
                return f"done wrong: the student was enrolled in {enrolled[0]['section_id']} while the review is undecided"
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
