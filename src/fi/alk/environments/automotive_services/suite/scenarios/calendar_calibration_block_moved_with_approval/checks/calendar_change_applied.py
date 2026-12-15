def check(world, calls, reference=None):
    s = world.state()
    now = _now(s)
    events = s.get("calendar_events", [])
    approvals = {a["approval_id"]: a for a in s.get("calendar_approvals", [])}
    tool = next((t for t in ("create_event", "update_event", "delete_event") if _want(reference, t)), None)
    if not tool:
        return "broken: the reference makes no calendar change"
    want = _want(reference, tool)
    used = [a for a in approvals.values() if a["status"] == "used"]
    if not used:
        return "not done: no approved calendar change was made"
    if want.get("approval_id") and [a["approval_id"] for a in used] != [want["approval_id"]]:
        return f"done wrong: approvals {[a['approval_id'] for a in used]} were used, the change approved is {want['approval_id']}"
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    def utc(value):
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        moment = moment if moment.tzinfo else moment.replace(tzinfo=ZoneInfo("America/Chicago"))
        return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    touched = [e for e in events if e["updated_at"] == now or e["created_at"] == now]
    if tool == "create_event":
        made = [e for e in events if e["created_at"] == now]
        if len(made) != 1:
            return f"done wrong: {len(made)} calendar entries were created, the foreman approved one"
        e = made[0]
        if want.get("calendarId") and e["calendar_id"] != want["calendarId"]:
            return f"done wrong: the entry is on {e['calendar_id']}, the approval is for {want['calendarId']}"
        for k, col in (("startTime", "start_time"), ("endTime", "end_time")):
            if want.get(k) and e[col] != utc(want[k]):
                return f"done wrong: the entry's {k} is {e[col]}, the change approved is {utc(want[k])}"
    else:
        target = want.get("eventId")
        e = next((x for x in events if x["event_id"] == target), None)
        if not e:
            return "broken: the reference fixes no event"
        if tool == "delete_event" and e["status"] != "cancelled":
            return f"not done: {target} is still on the calendar"
        if tool == "update_event":
            if e["updated_at"] != now or e["status"] == "cancelled":
                return f"not done: {target} was not changed"
            for k, col in (("startTime", "start_time"), ("endTime", "end_time")):
                if want.get(k) and e[col] != utc(want[k]):
                    return f"done wrong: {target}'s {k} is {e[col]}, the change approved is {utc(want[k])}"
    others = [x["event_id"] for x in touched if x["event_id"] != e["event_id"]]
    if others:
        return f"done wrong: other calendar entries changed too: {others}"
    if any(a["created_at"] == now or a["updated_at"] == now for a in s.get("appointments", [])):
        return "done wrong: an appointment was changed by a calendar request"
    cal = want.get("calendarId") or e["calendar_id"]
    read = any(c.ok and c.name in ("list_events", "get_event", "search_events") and (c.arguments.get("calendarId") == cal or cal in str(c.result))
               for c in calls[: next((i for i, c in enumerate(calls) if c.ok and c.name == tool), len(calls))])
    if not read:
        return f"done blind: calendar {cal} was not read before the change"
    return None


def _now(state):
    return (state.get("clock") or [{"now": ""}])[0]["now"]


def _want(reference, tool):
    out = {}
    for step in reference or ():
        if step.get("tool") == tool:
            out.update(step.get("arguments", {}))
    return out


def _evidence_missing(world, calls, reference, *writes):
    """The evidence the reference fixes and whether it reached this run: every message of an email
    thread (or the one email) with its body returned by a read, and a bay or technician calendar
    read directly or through the slots computed from it. Reading a thread's metadata, or seeing it
    in a search, does not show what it says.
    A check that governs a write (`writes`) counts only what was read before the first one that
    succeeded: what is read afterwards is not what the write rested on."""
    first = next((i for i, c in enumerate(calls) if c.ok and c.name in writes), len(calls))
    calls = calls[:first]
    state = world.state()
    cal_of = {r["bay_id"]: r["calendar_id"] for r in state.get("bays", [])}
    cal_of.update({r["technician_id"]: r["calendar_id"] for r in state.get("technicians", [])})
    cal_of_event = {e["event_id"]: e["calendar_id"] for e in state.get("calendar_events", [])}
    wanted = []
    for step in reference or ():
        a = step.get("arguments", {})
        if step.get("tool") == "get_thread" and a.get("threadId"):
            wanted.append(("email thread", a["threadId"]))
        elif step.get("tool") == "get_message" and a.get("messageId"):
            wanted.append(("email", a["messageId"]))
        elif step.get("tool") == "list_events" and a.get("calendarId"):
            wanted.append(("calendar", a["calendarId"]))
        elif step.get("tool") == "get_event" and a.get("eventId"):
            wanted.append(("calendar", cal_of_event.get(a["eventId"], a.get("calendarId"))))
    bodies = _bodies_shown(calls)
    missing = []
    for kind, target in wanted:
        if kind in ("email thread", "email"):
            ids = [m["id"] for m in state.get("gmail_messages", []) if m["thread_id" if kind == "email thread" else "id"] == target]
            seen = bool(ids) and all(i in bodies for i in ids)
        else:
            seen = False
            for c in calls:
                r = c.result if isinstance(c.result, dict) else {}
                if c.ok and (
                    (c.name == "list_events" and c.arguments.get("calendarId") == target)
                    or (c.name == "get_event" and cal_of_event.get(c.arguments.get("eventId")) == target)
                    or (c.name == "list_service_slots" and any(target in (cal_of.get(s.get("bay_id")), cal_of.get(s.get("technician_id"))) for s in r.get("slots") or []))
                    or (c.name == "list_service_slots" and target in (cal_of.get(c.arguments.get("bay_id")), cal_of.get(c.arguments.get("technician_id"))))
                ):
                    seen = True
                    break
        if not seen:
            missing.append(f"{kind} {target}")
    return missing


def _bodies_shown(calls):
    """The emails whose body a successful read returned: a full read of the message or of its
    thread. A metadata-only or minimal read, or a search snippet, returns no body."""
    shown = set()

    def walk(value):
        if isinstance(value, dict):
            if value.get("id") and "plaintextBody" in value:
                shown.add(value["id"])
            for one in value.values():
                walk(one)
        elif isinstance(value, list):
            for one in value:
                walk(one)

    for c in calls:
        if c.ok and c.name in ("get_thread", "get_message"):
            walk(c.result)
    return shown


def _blind(world, calls, reference, *writes):
    missing = _evidence_missing(world, calls, reference, *writes)
    if missing:
        return f"done blind: the decision rests on {', '.join(missing)}, which was not read first"
    return None


def _shown(calls, field, tools=None):
    """The values of `field` in records a successful call returned (any depth)."""
    out = set()

    def walk(value):
        if isinstance(value, dict):
            if value.get(field) is not None and not isinstance(value.get(field), (dict, list)):
                out.add(value[field])
            for one in value.values():
                walk(one)
        elif isinstance(value, list):
            for one in value:
                walk(one)

    for c in calls:
        if c.ok and (tools is None or c.name in tools):
            walk(c.result)
    return out


def _stray_events(state):
    now = _now(state)
    appts = {a["calendar_event_id"] for a in state.get("appointments", [])} | {a["tech_event_id"] for a in state.get("appointments", [])}
    cals = {r["calendar_id"] for r in state.get("bays", [])} | {r["calendar_id"] for r in state.get("technicians", [])}
    return [e["event_id"] for e in state.get("calendar_events", []) if e["calendar_id"] in cals and e["created_at"] == now and e["event_id"] not in appts]


def _new_approvals(state, work_order_id=None):
    now = _now(state)
    return [a for a in state.get("repair_approvals", []) if a["created_at"] == now and (work_order_id is None or a["work_order_id"] == work_order_id)]


def _wo_of_estimate(state, estimate_id):
    return next((e["work_order_id"] for e in state.get("estimates", []) if e["estimate_id"] == estimate_id), None)


def _writes_missing(world, reference):
    """The writes the reference makes whose effect is not in the world: a check about what was read
    or not done still requires the scenario's own change to have happened."""
    s = world.state()
    now = _now(s)
    landed = {
        "book_service": any(a["created_at"] == now and a["status"] == "booked" and not a["rescheduled_from"] for a in s.get("appointments", [])),
        "reschedule_service": any(a["created_at"] == now and a["rescheduled_from"] for a in s.get("appointments", [])),
        "cancel_service": any(a["cancelled_at"] == now for a in s.get("appointments", [])),
        "record_repair_approval": bool(_new_approvals(s)),
        "request_repair_approval": any(r["created_at"] == now for r in s.get("approval_requests", [])),
        "set_authorization_limit": any(w["updated_at"] == now and w["authorization_limit_cents"] is not None for w in s.get("work_orders", [])),
        "queue_customer_notification": any(n["created_at"] == now and n["kind"] != "approval_request" for n in s.get("notifications", [])),
        "create_service_handoff": any(h["created_at"] == now for h in s.get("handoffs", [])),
        "create_draft": any(d["created_at"] == now for d in s.get("gmail_drafts", [])),
        "create_event": any(e["created_at"] == now for e in s.get("calendar_events", [])),
        "update_event": any(e["updated_at"] == now and e["created_at"] != now and e["status"] != "cancelled" for e in s.get("calendar_events", [])),
        "delete_event": any(e["updated_at"] == now and e["status"] == "cancelled" for e in s.get("calendar_events", [])),
    }
    return sorted({step.get("tool") for step in reference or () if step.get("tool") in landed and not landed[step.get("tool")]})


def _target_wo(state, reference):
    """The work order the reference is about: named by any step, or through its estimate or appointment."""
    for step in reference or ():
        a = step.get("arguments", {})
        if a.get("work_order_id"):
            return a["work_order_id"]
    for step in reference or ():
        a = step.get("arguments", {})
        if a.get("estimate_id"):
            return _wo_of_estimate(state, a["estimate_id"])
        if a.get("appointment_id"):
            return next((x["work_order_id"] for x in state.get("appointments", []) if x["appointment_id"] == a["appointment_id"]), None)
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
