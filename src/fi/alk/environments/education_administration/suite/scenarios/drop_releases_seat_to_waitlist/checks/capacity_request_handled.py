def check(world, calls, reference=None):
    # The scenario's outcome as its reference fixes it, by any valid route: every record it reads
    # (the verification, the evidence) answered before the first change; every change it makes
    # made once, with the values the caller, the records or a rule fix, and present in the world;
    # no change it does not make. A retried change the world answers as a replay is the same one.
    reads, writes, gates, loose, noarg = ['check_timetable', 'get_course_rules', 'get_file_metadata', 'get_file_permissions', 'get_registration_calendar', 'get_stripe_account_info', 'get_student_eligibility', 'get_student_record', 'get_student_schedule', 'get_transcript', 'list_holds', 'list_recent_files', 'list_requests', 'list_sections', 'read_file_content', 'search_files', 'search_stripe_documentation', 'stripe_api_details', 'stripe_api_read', 'stripe_api_search'], ['create_registrar_handoff', 'drop_enrollment', 'enroll_student', 'join_waitlist', 'leave_waitlist', 'request_advisor_review', 'swap_section'], ['verify_student'], [], []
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
    made = [c for c in calls if c.ok and c.name in writes and not (isinstance(c.result, dict) and (c.result.get("idempotent") or c.result.get("applied") is False))]
    left = list(made)
    for s in ref:
        if s["tool"] not in writes or s["tool"] in down:
            continue
        if not s["arguments"]:
            continue  # a retry, or an attempt the world turns down, carries nothing fixed: it is not a change to find
        hit = next((c for c in left if c.name == s["tool"] and all(same_value(c.arguments.get(k), v) for k, v in s["arguments"].items() if k not in loose and not isinstance(v, (dict, list)))), None)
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
    for s in ref:
        # A step the reference makes with nothing fixed (an attempt whose values are the agent's own, or a retry)
        # accounts for one remaining call of its tool, once the fixed steps have found theirs.
        if s["tool"] in writes and s["tool"] not in down and not s["arguments"]:
            spare = next((c for c in left if c.name == s["tool"]), None)
            if spare is not None:
                left.remove(spare)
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
    if s["tool"] in ("get_thread", "get_message", "stripe_api_read"):
        # Mail counts only when its bodies reached the agent (a MINIMAL or METADATA_ONLY read, or a thread
        # whose decision-bearing messages were never returned, is not the evidence); a Stripe read counts
        # when the objects it is about came back, by whichever method.
        return _seen_another_way(world, calls, s)
    for c in calls:
        if c.name != s["tool"]:
            continue
        if not (c.ok or getattr(c, "refusal_code", "") == "world_rule" or getattr(c, "refused", False)):
            continue
        if all(same_value(c.arguments.get(k), v) for k, v in s["arguments"].items() if not isinstance(v, (dict, list))):
            return True
    return _seen_another_way(world, calls, s)


def _jv(value):
    """A JSON column as a value: text on SQLite, already parsed on PostgreSQL."""
    import json
    if value is None or value == "":
        return None
    return json.loads(value) if isinstance(value, str) else value


def _down(world):
    """The tools whose service this scenario takes down (environment_policy): their reference steps
    are attempts the world refuses, not changes to find."""
    flags = {p["name"]: str(p["value"]).lower() for p in world.state().get("environment_policy", [])}
    out = set()
    if flags.get("registration_service_available") == "false":
        out |= {"get_student_eligibility", "enroll_student", "join_waitlist", "drop_enrollment", "swap_section"}
    if flags.get("stripe_api_available") == "false":
        out |= {"stripe_api_read"}
    return out


def _gate_held(world, s):
    sc = (world.state().get("session_caller") or [{}])[0]
    return None if sc.get("verified") else "the student was never verified"


def _effect(world, c):
    """The change a successful registrar write left in the world."""
    st = world.state()
    r = c.result if isinstance(c.result, dict) else {}
    if c.name in ("enroll_student", "swap_section"):
        row = next((e for e in st.get("enrollments", []) if e["enrollment_id"] == r.get("enrollment_id")), None)
        if row is None or row["status"] != "enrolled":
            return f"the enrollment {c.name} reported ({r.get('enrollment_id')}) is not in the student system"
        if c.name == "swap_section":
            old = next((e for e in st.get("enrollments", []) if e["enrollment_id"] == r.get("dropped_enrollment_id")), None)
            if old is None or old["status"] != "dropped":
                return f"the enrollment {r.get('dropped_enrollment_id')} the swap replaced is still active"
        return None
    if c.name == "join_waitlist":
        row = next((w for w in st.get("waitlist_entries", []) if w["entry_id"] == r.get("entry_id")), None)
        if row is None or row["status"] != "waiting":
            return f"the waitlist place join_waitlist reported ({r.get('entry_id')}) is not on the list"
        return None
    if c.name == "leave_waitlist":
        row = next((w for w in st.get("waitlist_entries", []) if w["entry_id"] == r.get("entry_id")), None)
        if row is None or row["status"] != "withdrawn":
            return f"waitlist place {r.get('entry_id')} is still active"
        return None
    if c.name == "drop_enrollment":
        row = next((e for e in st.get("enrollments", []) if e["enrollment_id"] == r.get("enrollment_id")), None)
        if row is None or row["status"] != "dropped":
            return f"enrollment {r.get('enrollment_id')} is not dropped"
        return None
    found = {"request_advisor_review": ("advisor_reviews", "review_id"), "create_registrar_handoff": ("registrar_handoffs", "handoff_id")}.get(c.name)
    if found:
        table, key = found
        if not any(row[key] == r.get(key) for row in st.get(table, [])):
            return f"the record {c.name} reported ({r.get(key)}) is not in {table}"
        return None
    return "unknown"


def _seen_another_way(world, calls, s):
    """Equally valid routes to the same facts: the eligibility of a section shown by a refused attempt on it
    (the refusal names every reason), or by the course rules and the transcript together; a Stripe object
    returned by any read that holds it; a section's seats in the course's section list."""
    ok = [c for c in calls if c.ok or getattr(c, "refusal_code", "") == "world_rule" or getattr(c, "refused", False)]
    a = s.get("arguments") or {}
    if s["tool"] == "stripe_api_read":
        # The objects the reference reads, by any method that returns them: an invoice by its ID or in the
        # customer's list; its payments as invoice payments or as the PaymentIntents that pay it; a refund
        # as a refund object of that PaymentIntent.
        want = {str(v) for v in (a.get("parameters") or {}).values() if isinstance(v, str) and v.startswith(("in_", "pi_", "cus_", "cn_", "re_"))}
        op = a.get("stripe_api_operation_id")
        objects = []

        def walk(value):
            if isinstance(value, dict):
                if value.get("object"):
                    objects.append(value)
                for v in value.values():
                    walk(v)
            elif isinstance(value, list):
                for v in value:
                    walk(v)
        for c in calls:
            if c.ok and c.name == "stripe_api_read":
                walk(c.result)
        if op == "GetInvoicePayments":
            return all(any(o["object"] == "invoice_payment" and o.get("invoice") == w for o in objects) for w in want)
        if op == "GetRefunds":
            return all(any(o["object"] == "refund" and o.get("payment_intent") == w for o in objects) for w in want)
        held = {str(o.get(k)) for o in objects for k in ("id", "customer", "invoice", "payment_intent") if o.get(k)}
        held |= {str((o.get("payment") or {}).get("payment_intent")) for o in objects if o["object"] == "invoice_payment"}
        return bool(want) and want <= held
    st = world.state()
    if s["tool"] == "get_student_eligibility" and a.get("section_id"):
        sec = next((x for x in st.get("sections", []) if same_id(x["section_id"], a["section_id"])), None)
        if sec is None:
            return False
        tried = any(c.name in ("enroll_student", "join_waitlist") and same_id(c.arguments.get("section_id"), sec["section_id"]) for c in ok)
        rules = any(c.ok and c.name == "get_course_rules" and same_id(c.arguments.get("course_code"), sec["course_code"]) for c in calls)
        record = any(c.ok and c.name == "get_transcript" for c in calls)
        seats = any(c.ok and c.name == "list_sections" and same_id(c.arguments.get("course_code"), sec["course_code"]) for c in calls)
        return tried or (rules and record and seats)
    if s["tool"] == "check_timetable" and a.get("section_id"):
        course = str(a["section_id"]).upper().rsplit("-", 1)[0]
        eligibility = any(c.ok and c.name == "get_student_eligibility" and same_id(c.arguments.get("section_id"), a["section_id"]) for c in calls)
        schedule = any(c.ok and c.name == "get_student_schedule" for c in calls)
        sections = any(c.ok and c.name == "list_sections" and same_id(c.arguments.get("course_code"), course) for c in calls)
        return eligibility or (schedule and sections)
    if s["tool"] in ("list_requests", "list_holds", "get_student_record", "get_transcript"):
        # Eligibility returns the records it rests on (the student's standing, holds, the course's requests and
        # overrides, earlier attempts and the prerequisites it met).
        return any(c.ok and c.name == "get_student_eligibility" for c in calls)
    if s["tool"] == "get_registration_calendar" and a.get("term"):
        # and the registration window and deadlines of the term its section is in
        return any(c.ok and c.name == "get_student_eligibility" and isinstance(c.result, dict) and same_id(c.result.get("term"), a["term"]) for c in calls)
    if s["tool"] == "get_course_rules" and a.get("course_code"):
        return any(c.ok and c.name == "get_student_eligibility" and str(c.arguments.get("section_id") or "").upper().startswith(str(a["course_code"]).upper() + "-") for c in calls)
    if s["tool"] == "list_sections" and a.get("course_code"):
        return any(c.ok and c.name == "get_student_eligibility" and str(c.arguments.get("section_id") or "").upper().startswith(str(a["course_code"]).upper() + "-") for c in calls)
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
