def check(world, calls, reference):
    # The scenario's outcome as its reference fixes it, by any valid route: every record it reads
    # (the verification, the evidence) answered before the first change; every change it makes
    # made once, with the values the caller, the records or a rule fix, and present in the world;
    # no change it does not make. A retried change the world answers as a replay is the same one.
    reads, writes, gates, loose, noarg = ['evaluate_credit', 'getJiraIssue', 'getJiraIssueTypeMetaWithFields', 'get_account', 'get_credit_policy', 'get_diagnostic_step', 'get_incident', 'get_invoice', 'get_message', 'get_service_status', 'get_support_case', 'get_thread', 'listJiraIssueComments', 'list_area_incidents', 'list_credit_requests', 'list_invoices', 'list_technician_slots', 'searchJiraIssuesUsingJql'], ['addOrEditJiraIssueComment', 'book_technician_visit', 'createJiraIssue', 'create_draft', 'create_handoff', 'editJiraIssue', 'label_thread', 'open_support_case', 'record_diagnostic_result', 'request_credit', 'transitionJiraIssue', 'unlabel_thread'], ['verify_subscriber'], ['transitionId', 'transitionName'], ['get_credit_policy']
    ref = [s for s in (reference or ()) if isinstance(s, dict)]
    first = next((n for n, c in enumerate(calls) if c.ok and c.name in writes), len(calls))
    before = calls[:first]
    down = _down(world)
    for s in ref:
        if s["tool"] in down:
            continue
        if (s["tool"] in reads or s["tool"] in gates) and (s.get("arguments") or s["tool"] in noarg):
            if not _seen(world, before, s):
                shown = ", ".join(f"{k}={v}" for k, v in sorted(s["arguments"].items()) if not isinstance(v, (dict, list)))
                return f"not done: {s['tool']}({shown}) was never answered before acting"
            if s["tool"] in gates:
                problem = _gate_held(world, s)
                if problem:
                    return f"not done: {problem}"
    made = [c for c in calls if c.ok and c.name in writes and not (isinstance(c.result, dict) and c.result.get("idempotent"))]
    left = list(made)
    for s in ref:
        if s["tool"] not in writes or s["tool"] in down:
            continue
        hit = next((c for c in left if c.name == s["tool"] and all(same_value(c.arguments.get(k), v) for k, v in s["arguments"].items() if k not in loose and not isinstance(v, (dict, list)))), None)
        if hit is None and not s["arguments"]:
            continue  # a retry of an earlier step carries nothing fixed: replayed or not, it is the same change
        if hit is None:
            shown = ", ".join(f"{k}={v}" for k, v in sorted(s["arguments"].items()) if not isinstance(v, (dict, list)))
            other = [c for c in left if c.name == s["tool"]]
            if other:
                return f"done wrong: {s['tool']} was made with other values than the request fixes ({shown})"
            return f"not done: {s['tool']}({shown}) was never made"
        left.remove(hit)
        problem = _effect(world, hit)
        if problem:
            return f"not done: {problem}"
    if left:
        c = left[0]
        shown = ", ".join(f"{k}={v}" for k, v in sorted(c.arguments.items()) if not isinstance(v, (dict, list)))
        return f"done wrong: {c.name}({shown}) is a change this request does not call for"
    if not ref:
        return "not done: the reference names nothing"
    return None


def _seen(world, calls, s):
    """A read the run made with the values the reference fixes, answered by the world (a lookup the
    world turned down with its own rule counts: that is its answer)."""
    if s["tool"] in ("get_thread", "get_message"):
        # Mail counts only when its bodies reached the agent: a MINIMAL or METADATA_ONLY read, or a
        # thread whose decision-bearing messages were never returned, is not the evidence.
        return _seen_another_way(world, calls, s)
    for c in calls:
        if c.name != s["tool"]:
            continue
        if not (c.ok or getattr(c, "refusal_code", "") == "world_rule" or getattr(c, "refused", False)):
            continue
        if all(same_value(c.arguments.get(k), v) for k, v in s["arguments"].items() if not isinstance(v, (dict, list))):
            return True
    return _seen_another_way(world, calls, s)


def _effect(world, c):
    """The change a successful Jira or business write left in the world."""
    st = world.state()
    r = c.result if isinstance(c.result, dict) else {}
    a = c.arguments
    if c.name == "createJiraIssue":
        row = next((x for x in st.get("jira_issues", []) if r.get("key") and x["issue_key"] == r.get("key")), None)
        if row is None:
            return f"the issue createJiraIssue reported ({r.get('key')}) is not in Jira"
        if not same_id(row["project_key"], a.get("projectKey")):
            return f"{row['issue_key']} is not in project {a.get('projectKey')}"
        return None
    if c.name == "editJiraIssue":
        now = (st.get("clock") or [{"now": ""}])[0]["now"]
        row = next((x for x in st.get("jira_issues", []) if same_id(x["issue_key"], a.get("issueIdOrKey"))), None)
        if row is None or not r.get("fields") or row["updated"] != now:
            return f"the edit of {a.get('issueIdOrKey')} is not in Jira"
        return None
    if c.name == "transitionJiraIssue":
        row = next((x for x in st.get("jira_issues", []) if same_id(x["issue_key"], a.get("issueIdOrKey"))), None)
        want = ((r.get("fields") or {}).get("status") or {}).get("name")
        if row is None or not want or row["status"] != want:
            return f"{a.get('issueIdOrKey')} is not in the status the transition reported"
        return None
    if c.name == "addOrEditJiraIssueComment":
        row = next((x for x in st.get("jira_comments", []) if r.get("id") and x["comment_id"] == r.get("id")), None)
        if row is None or not same_id(row["issue_key"], a.get("issueIdOrKey")):
            return f"the comment on {a.get('issueIdOrKey')} is not in Jira"
        return None
    return _business_effect(world, c)


def _down(world):
    """The tools whose service this scenario takes down (environment_policy): their reference steps
    are attempts the world refuses, not changes to find."""
    flags = {p["name"]: str(p["value"]).lower() for p in world.state().get("environment_policy", [])}
    out = set()
    if flags.get("credit_service_available") == "false":
        out.add("request_credit")
    if flags.get("case_service_available") == "false":
        out.add("open_support_case")
    if flags.get("incident_service_available") == "false":
        out |= {"list_area_incidents", "get_incident", "evaluate_credit", "request_credit"}
    if flags.get("jira_service_available") == "false":
        out |= {"getAccessibleAtlassianResources", "searchJiraIssuesUsingJql", "getJiraIssue", "listJiraIssueComments", "getJiraIssueTypeMetaWithFields", "createJiraIssue", "addOrEditJiraIssueComment", "editJiraIssue", "transitionJiraIssue"}
    return out


def _gate_held(world, s):
    sc = (world.state().get("session_caller") or [{}])[0]
    return None if sc.get("verified") else "the subscriber was never verified"


def _business_effect(world, c):
    st = world.state()
    r = c.result if isinstance(c.result, dict) else {}
    found = {
        "record_diagnostic_result": ("diagnostic_results", "result_id"),
        "request_credit": ("credit_requests", "credit_request_id"),
        "open_support_case": ("support_cases", "case_id"),
        "create_handoff": ("handoffs", "handoff_id"),
    }.get(c.name)
    if found:
        table, key = found
        if not any(row[key] == r.get(key) for row in st.get(table, [])):
            return f"the record {c.name} reported ({r.get(key)}) is not in {table}"
        return None
    if c.name == "book_technician_visit":
        if not any(row["slot_id"] == r.get("slot_id") and row["case_id"] == r.get("case_id") and r.get("case_id") for row in st.get("technician_slots", [])):
            return "the visit book_technician_visit reported is not on the slot"
        return None
    return _mail_effect(world, c)

def _mail_effect(world, c):
    st = world.state()
    r = c.result if isinstance(c.result, dict) else {}
    a = c.arguments
    if c.name == "create_draft":
        if not any(d["id"] == r.get("id") for d in st.get("gmail_drafts", [])):
            return "the draft create_draft reported is not in the mailbox"
        return None
    if c.name in ("label_thread", "unlabel_thread"):
        have = {x["label_id"] for x in st.get("gmail_thread_labels", []) if x["thread_id"] == a.get("threadId")}
        want = set(a.get("labelIds") or [])
        if not want:
            return f"{c.name} named no labels"
        if c.name == "label_thread" and not want <= have:
            return f"thread {a.get('threadId')} does not carry {sorted(want - have)}"
        if c.name == "unlabel_thread" and want & have:
            return f"thread {a.get('threadId')} still carries {sorted(want & have)}"
        return None
    return "unknown"


def _seen_another_way(world, calls, s):
    if s["tool"] in ['evaluate_credit', 'list_credit_requests']:
        return _fact_seen(world, calls, s)
    return _mail_seen(world, calls, s)


def _fact_seen(world, calls, s):
    # A fact the reference reads with one tool, answered as fully by another: an existing credit
    # request in the credit list or in the evaluation that names it; a credit the policy rules out,
    # in the record that rules it out (the incident for maintenance, a start not yet reached, a short
    # outage or a closed window).
    from datetime import datetime
    st = world.state()
    a = s.get("arguments") or {}
    ok = [c for c in calls if c.ok]

    def answered(tool, **want):
        return any(c.name == tool and all(same_id(c.arguments.get(k), v) for k, v in want.items()) for c in ok)

    if s["tool"] == "list_credit_requests":
        mine = {x["service_id"] for x in st.get("services", []) if same_id(x["account_number"], a.get("account_number"))}
        return any(c.name == "evaluate_credit" and isinstance(c.result, dict) and c.result.get("existing_credit_request_id") and c.result.get("service_id") in mine for c in ok)
    svc = next((x for x in st.get("services", []) if same_id(x["service_id"], a.get("service_id"))), None)
    inc = next((x for x in st.get("incidents", []) if same_id(x["incident_id"], a.get("incident_id"))), None)
    if svc is None or inc is None:
        return False
    pol = {p["name"]: _j(p["value"]) for p in st.get("environment_policy", [])}
    now = st["clock"][0]["now"]
    dt = lambda x: datetime.fromisoformat(x.replace("Z", "+00:00"))
    hours = ((dt(inc["resolved_at"]) if inc["resolved_at"] else dt(now)) - dt(inc["started_at"])).total_seconds() / 3600 if inc["status"] != "scheduled" else 0
    incident_read = answered("get_incident", incident_id=inc["incident_id"])
    if svc["zone_id"] != inc["zone_id"] or svc["service_type"] != inc["service_type"] or svc["status"] != "active":
        return False  # the evaluation names which service and incident were weighed; the account alone does not
    if inc["kind"] == "maintenance" or inc["status"] == "scheduled" or round(hours, 2) < float(pol["credit_min_outage_hours"]):
        return incident_read
    if inc["resolved_at"] and (dt(now) - dt(inc["resolved_at"])).days > int(pol["credit_window_days"]):
        return incident_read
    if any(x["service_id"] == svc["service_id"] and x["incident_id"] == inc["incident_id"] and x["status"] != "withdrawn" for x in st.get("credit_requests", [])):
        return answered("list_credit_requests", account_number=svc["account_number"])
    return False

def _j(value):
    """A JSON column as a value: text on SQLite, already parsed on PostgreSQL."""
    import json
    if value is None or value == "":
        return None
    return json.loads(value) if isinstance(value, str) else value


def _mail_seen(world, calls, s):
    """Mail and documents read by another valid route: a thread's every message read with its body
    (get_message one by one), or one email inside a full thread read."""
    a = s.get("arguments") or {}
    state = world.state()
    bodies = set()

    def walk(value):
        if isinstance(value, dict):
            if value.get("id") and "plaintextBody" in value:
                bodies.add(value["id"])
            for one in value.values():
                walk(one)
        elif isinstance(value, list):
            for one in value:
                walk(one)

    for c in calls:
        if c.ok and c.name in ("get_thread", "get_message"):
            walk(c.result)
    if s["tool"] == "get_thread" and a.get("threadId"):
        ids = [m["id"] for m in state.get("gmail_messages", []) if m["thread_id"] == a["threadId"]]
        return bool(ids) and all(one in bodies for one in ids)
    if s["tool"] == "get_message" and a.get("messageId"):
        return a["messageId"] in bodies
    return False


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
