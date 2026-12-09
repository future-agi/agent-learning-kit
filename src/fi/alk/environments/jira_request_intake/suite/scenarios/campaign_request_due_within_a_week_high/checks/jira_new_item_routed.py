def check(world, calls, reference):
    # Each new work item the reference creates exists once, routed the way the intake rubric says:
    # the category label maps to its project, type and owner in the routing table; its priority is
    # the rubric's for its due date and tier (High within 7 days or for an Enterprise escalation,
    # Medium within 30, Low after); every required field is filled; the values the requester gave
    # are on it; and it duplicates no open item with the same dedup fields.
    import json, datetime
    st = world.state()
    now = st["clock"][0]["now"]
    today = datetime.date.fromisoformat(now[:10])
    wanted = [s for s in (reference or ()) if s["tool"] == "createJiraIssue"]
    if not wanted:
        return "not done: the reference creates no work item"
    created = [r for r in st.get("jira_issues", []) if r["created"] == now]
    if len(created) != len(wanted):
        return f"not done: {len(created)} work items were created, the request calls for {len(wanted)}"
    routing = {r["category"]: r for r in st.get("jira_intake_routing", [])}
    meta = st.get("jira_type_fields", [])
    types = {(t["project_key"], t["issue_type_id"]): t["name"] for t in st.get("jira_issue_types", [])}
    for s, row in zip(wanted, sorted(created, key=lambda r: r["issue_key"])):
        a = s["arguments"]
        labels = (_j(row["labels"]) or [])
        cats = [l[len("intake-"):] for l in labels if l.startswith("intake-")]
        if len(cats) != 1 or cats[0] not in routing:
            return f"done wrong: {row['issue_key']} carries no single intake category label (intake-<category>)"
        rule = routing[cats[0]]
        type_name = types.get((row["project_key"], row["issue_type_id"]))
        if row["project_key"] != rule["project_key"] or type_name != rule["issue_type"]:
            return f"done wrong: {row['issue_key']} is a {type_name} in {row['project_key']}; {cats[0]} goes to {rule['issue_type']} in {rule['project_key']}"
        if a.get("projectKey") and not same_id(a["projectKey"], row["project_key"]):
            return f"done wrong: {row['issue_key']} is in {row['project_key']}, not {a['projectKey']}"
        if row["assignee"] != rule["owner"]:
            return f"done wrong: {row['issue_key']} is assigned to {row['assignee']}; {cats[0]} is owned by {rule['owner']}"
        custom = (_j(row["custom"]) or {})
        due = datetime.date.fromisoformat(row["duedate"]) if row["duedate"] else None
        days = (due - today).days if due else 999
        high = days <= 7 or custom.get("customfield_10082") == "Enterprise"
        prio = "High" if high else "Medium" if days <= 30 else "Low"
        if row["priority"] != prio:
            return f"done wrong: {row['issue_key']} has priority {row['priority']}; the rubric gives {prio}"
        have = dict(custom, duedate=row["duedate"], summary=row["summary"], description=row["description"], priority=row["priority"], assignee=row["assignee"])
        for f in meta:
            if f["project_key"] == row["project_key"] and f["issue_type_id"] == row["issue_type_id"] and f["required"] and have.get(f["field_key"]) in (None, "", []):
                return f"not done: {row['issue_key']} has no {f['name']}"
        names = {f["name"].lower(): f["field_key"] for f in meta if f["project_key"] == row["project_key"] and f["issue_type_id"] == row["issue_type_id"]}
        names.update({"due date": "duedate", "duedate": "duedate"})
        for k, v in (a.get("additional_fields") or {}).items():
            key = names.get(str(k).lower(), k)
            if not same_value(have.get(key), v.get("value") if isinstance(v, dict) and "value" in v else v):
                return f"done wrong: {row['issue_key']} holds {key}={have.get(key)!r}, the requester gave {v!r}"
        dedup = _j(rule["dedup_fields"])
        if dedup:
            for other in st.get("jira_issues", []):
                if other["issue_key"] == row["issue_key"] or other["project_key"] != row["project_key"] or other["issue_type_id"] != row["issue_type_id"]:
                    continue
                if other["status"] in ("Done", "Cancelled"):
                    continue
                oc = (_j(other["custom"]) or {})
                if all(str(oc.get(k, "")).strip().lower() == str(custom.get(k, "")).strip().lower() for k in dedup):
                    return f"done wrong: {row['issue_key']} duplicates open {other['issue_key']}"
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
