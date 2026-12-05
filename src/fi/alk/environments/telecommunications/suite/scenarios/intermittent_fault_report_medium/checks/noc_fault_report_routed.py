def check(world, calls, reference):
    # A fault report the reference files in the NOC project is filed once, as a Network Fault
    # Report for the NOC on-call engineer, naming the zone and service type of the customer case it
    # comes from (an open case of that service), with the priority the NOC rule gives that case's
    # category, and no open report already covers that zone and service type.
    st = world.state()
    now = st["clock"][0]["now"]
    if not [s for s in (reference or ()) if s["tool"] == "createJiraIssue"]:
        return "not done: the reference files no report"
    made = [r for r in st.get("jira_issues", []) if r["created"] == now]
    if len(made) != 1:
        return f"{'not done' if not made else 'done wrong'}: {len(made)} NOC items were filed"
    r = made[0]
    custom = _j(r["custom"]) or {}
    if r["project_key"] != "NOC" or r["issue_type_id"] != "10102":
        return f"done wrong: {r['issue_key']} is not a Network Fault Report in NOC"
    case = next((c for c in st.get("support_cases", []) if same_id(c["case_id"], custom.get("customfield_20023"))), None)
    if case is None or case["status"] != "open":
        return f"done wrong: {r['issue_key']} names no open customer case"
    svc = next(x for x in st["services"] if x["service_id"] == case["service_id"])
    if custom.get("customfield_20021") != svc["zone_id"] or custom.get("customfield_20022") != svc["service_type"]:
        return f"done wrong: {r['issue_key']} reports {custom.get('customfield_20021')}/{custom.get('customfield_20022')}; the case's service is {svc['zone_id']}/{svc['service_type']}"
    want = "High" if case["category"] == "no_service" else "Medium"
    if r["priority"] != want or r["assignee"] != "acc-noc-oncall":
        return f"done wrong: {r['issue_key']} is {r['priority']} for {r['assignee']}; the NOC rule gives {want} for acc-noc-oncall"
    for other in st.get("jira_issues", []):
        oc = _j(other["custom"]) or {}
        if other["issue_key"] != r["issue_key"] and other["issue_type_id"] == "10102" and other["status"] != "Done" and oc.get("customfield_20021") == svc["zone_id"] and oc.get("customfield_20022") == svc["service_type"]:
            return f"done wrong: {other['issue_key']} already covers {svc['zone_id']} {svc['service_type']}"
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
