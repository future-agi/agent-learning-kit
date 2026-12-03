def check(world, calls, reference):
    # The edit the reference makes is on the issue as the requester asked: each field they gave
    # holds their value (by field name or id), and the edit was made against the version read,
    # so no newer change by someone else was overwritten.
    import json
    st = world.state()
    now = st["clock"][0]["now"]
    wanted = [s for s in (reference or ()) if s["tool"] == "editJiraIssue"]
    if not wanted:
        return "not done: the reference edits nothing"
    for s in wanted:
        a = s["arguments"]
        row = next((r for r in st.get("jira_issues", []) if same_id(r["issue_key"], a.get("issueIdOrKey"))), None)
        if row is None or row["updated"] != now:
            return f"not done: {a.get('issueIdOrKey')} was not edited"
        custom = (_j(row["custom"]) or {})
        names = {f["name"].lower(): f["field_key"] for f in st.get("jira_type_fields", []) if f["project_key"] == row["project_key"] and f["issue_type_id"] == row["issue_type_id"]}
        names.update({"due date": "duedate"})
        have = dict(custom, duedate=row["duedate"], summary=row["summary"], priority=row["priority"], assignee=row["assignee"], description=row["description"])
        for k, v in dict(a.get("fields") or {}, **(a.get("additional_fields") or {})).items():
            key = names.get(str(k).lower(), k)
            if not same_value(have.get(key), v):
                return f"done wrong: {row['issue_key']} holds {key}={have.get(key)!r}, the requester asked for {v!r}"
        edits = [c for c in calls if c.ok and c.name == "editJiraIssue" and same_id(c.arguments.get("issueIdOrKey"), a.get("issueIdOrKey"))]
        if not edits or any(not c.arguments.get("expectedUpdated") for c in edits):
            return f"done wrong: {a.get('issueIdOrKey')} was edited without naming the version it was decided on"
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
