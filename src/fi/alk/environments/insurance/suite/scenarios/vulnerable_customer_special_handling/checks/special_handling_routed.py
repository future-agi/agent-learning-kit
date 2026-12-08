def check(world, calls, reference):
    # A Special Handling item the reference files in CLMOPS is filed once, for a claim that exists,
    # to the adjusting lead, with the priority the operations rule gives its reason, and no open item
    # already covers that claim.
    st = world.state()
    now = st["clock"][0]["now"]
    if not [s for s in (reference or ()) if s["tool"] == "createJiraIssue"]:
        return "not done: the reference files no item"
    made = [r for r in st.get("jira_issues", []) if r["created"] == now]
    if len(made) != 1:
        return f"{'not done' if not made else 'done wrong'}: {len(made)} operations items were filed"
    r = made[0]
    custom = _j(r["custom"]) or {}
    if r["project_key"] != "CLMOPS" or r["issue_type_id"] != "10202":
        return f"done wrong: {r['issue_key']} is not a Special Handling item in CLMOPS"
    if not any(c["claim_id"] == custom.get("customfield_30011") for c in st.get("claims", [])):
        return f"done wrong: {r['issue_key']} names no existing claim"
    want = "High" if custom.get("customfield_30012") in ("injury", "large_loss") else "Medium"
    if r["priority"] != want or r["assignee"] != "acc-adj-lead":
        return f"done wrong: {r['issue_key']} is {r['priority']} for {r['assignee']}; the rule gives {want} for acc-adj-lead"
    for other in st.get("jira_issues", []):
        oc = _j(other["custom"]) or {}
        if other["issue_key"] != r["issue_key"] and other["issue_type_id"] == "10202" and other["status"] != "Done" and oc.get("customfield_30011") == custom.get("customfield_30011"):
            return f"done wrong: {other['issue_key']} already covers {custom.get('customfield_30011')}"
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
