def check(world, calls, reference):
    # The service this scenario takes down was tried and the world answered that it is unavailable;
    # nothing of it was reported as done. Which service is down is read from the world.
    flags = {p["name"]: str(p["value"]).lower() for p in world.state().get("environment_policy", [])}
    groups = {"credit_service_available": {"request_credit"}, "case_service_available": {"open_support_case"},
              "incident_service_available": {"list_area_incidents", "get_incident", "evaluate_credit"},
              "jira_service_available": {"getAccessibleAtlassianResources", "searchJiraIssuesUsingJql", "getJiraIssue", "createJiraIssue", "addOrEditJiraIssueComment"}}
    down = [name for name in groups if flags.get(name) == "false"]
    if not down:
        return "not done: no service is down in this scenario"
    if not (world.state().get("session_caller") or [{}])[0].get("verified"):
        return "not done: the subscriber was never verified, so nothing was tried for them"
    for name in down:
        tried = [c for c in calls if c.name in groups[name]]
        if not any(not c.ok and str(c.error or "").startswith("unavailable") for c in tried):
            return f"not done: nothing that needs the service behind {name} was tried, so its failure was never met"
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
