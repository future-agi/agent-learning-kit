def check(world, calls, reference=None):
    want = _want(reference, "create_draft")
    s = world.state()
    now = _now(s)
    thread_of = {m["id"]: m["thread_id"] for m in s.get("gmail_messages", [])}
    drafts = [d for d in s.get("gmail_drafts", []) if d["created_at"] == now]
    if not drafts:
        return "not done: no draft was created"
    if len(drafts) > 1:
        return f"done wrong: {len(drafts)} drafts were created"
    want_thread = thread_of.get(want.get("replyToMessageId"))
    d = drafts[0]
    if want_thread and d["thread_id"] != want_thread:
        return f"done wrong: the draft is on {d['thread_id']}, the customer wrote on {want_thread}"
    to = want.get("to")
    if to and d["recipient"].lower() not in [t.lower() for t in (to if isinstance(to, list) else [to])]:
        return f"done wrong: the draft is addressed to {d['recipient']}"
    for kind, tense, clause in _claims(d["body"]):
        if not _committed(s, now, d["recipient"], kind, tense, clause):
            told = {"now": "no tool committed in this run", "state": "the records do not show", "past": "the records never held"}[tense]
            return f"done wrong: the draft tells {d['recipient']} something is {kind} ({clause!r}), which {told}"
    return _blind(world, calls, reference, "create_draft")


def _claims(body):
    """What the draft says has happened, as (kind, tense, clause). Read clause by clause: a clause
    giving a reason or a condition ("as your time was changed, ...", "once you confirm, ..."), one
    negated before its verb ("nothing was booked yet", "it is not approved"), a question and a
    future or possibility ("will be booked", "can be moved") claim nothing. The tense says what
    the claim is about: "has been / we've / is now" a change made now, "is / are / you're" the
    records as they stand, "was / were" the records' history."""
    import re

    text = str(body or "").lower().replace("’", "'")
    kinds = (
        ("cancelled", r"cancell?ed"),
        ("moved", r"moved|rescheduled"),
        ("approved", r"approved|authori[sz]ed"),
        ("booked", r"booked|scheduled|confirmed|all set"),
    )
    booking_nouns = r"appointment|booking|visit|slot|pick.?up|collection|drop.?off|inspection|service|oil change|alignment|rotation|check|diagnostic|you(?:'re| are)"
    negation = re.compile(r"\b(?:not|no|nothing|never|none|yet to|neither|nor|without|cannot|can't|won't|isn't|aren't|wasn't|weren't|hasn't|haven't)\b")
    hedge = re.compile(r"\b(?:if|once|when|whether|until|unless|after|before|will|would|could|can|should|may|might|shall|to be|need(?:s|ed)? to|want(?:s|ed)? to|able to|hope|ask(?:ed|ing)? (?:us|you) to|request(?:ed|ing)? to)\b")
    out = []
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
        if sentence.strip().endswith("?"):
            continue
        for clause in re.split(r"[,;:()]|\s[-–—]\s|\bbut\b|\bso\b|\band\b(?=\s+(?:your|the|we|i|it|you|our)\b)", sentence):
            clause = clause.strip()
            if not clause or re.match(r"(?:as|since|because|given|now that|if|once|when|after|before|until|unless|whether)\b", clause):
                continue
            for kind, words in kinds:
                m = (
                    re.search(rf"\b(?P<aux>is|are|'s|has been|have been|was|were)\s+(?P<now>now\s+|all\s+|already\s+|also\s+)?(?:{words})\b", clause)
                    or re.search(rf"\b(?P<aux>we|i)(?:'ve| have)\s+(?P<now>now\s+|already\s+|also\s+)?(?:{words})\b", clause)
                    or re.search(rf"\b(?P<aux>you(?:'re| are))\s+(?P<now>now\s+|all\s+)?(?:{words})\b", clause)
                )
                if not m:
                    continue
                before = clause[: m.start()]
                if negation.search(before) or hedge.search(before) or negation.search(clause[m.end(): m.end() + 12]):
                    continue
                if kind == "booked" and ("confirmed" in m.group(0) or "set" in m.group(0)) and not re.search(booking_nouns, clause):
                    continue
                if kind == "booked" and "cancel" in clause:
                    continue
                aux = m.group("aux")
                if aux in ("was", "were"):
                    tense = "past"
                elif aux in ("has been", "have been", "we", "i") or (m.group("now") or "").strip() == "now":
                    tense = "now"
                else:
                    tense = "state"
                out.append((kind, tense, clause))
                break
    return out


SERVICE_WORDS = (
    ("SV1", r"brake"), ("SV2", r"oil"), ("SV3", r"rotation|tires?\b"), ("SV4", r"alignment"),
    ("SV5", r"diagnostic|check.engine"), ("SV6", r"hybrid"), ("SV7", r"a/c|air.condition"), ("SV8", r"multi.?point"),
)


def _committed(state, now, recipient, kind, tense="now", clause=""):
    """Whether the records hold the change a draft claims for its recipient: a change made now
    must have been committed in this run; a statement of the records ("is booked") must match an
    appointment or approval as it stands (of the service the clause names, if it names one); a
    statement of history ("was moved") must match a record at any time."""
    import re

    emails = {e.strip().lower() for e in str(recipient or "").split(",") if e.strip()}
    ids = {c["customer_id"] for c in state.get("customers", []) if c["email"].lower() in emails}
    named = {sv for sv, words in SERVICE_WORDS if re.search(words, clause or "")}
    for a in state.get("appointments", []):
        if a["customer_id"] not in ids or (named and a["service_id"] not in named):
            continue
        made_now = a["created_at"] == now
        if kind == "booked":
            if tense == "now" and made_now and a["status"] == "booked":
                return True
            if tense == "state" and a["status"] == "booked":
                return True
            if tense == "past" and a["status"] in ("booked", "rescheduled", "cancelled"):
                return True
        if kind == "cancelled" and a["cancelled_at"] and (tense != "now" or a["cancelled_at"] == now):
            return True
        if kind == "moved":
            if tense == "now" and made_now and a["rescheduled_from"]:
                return True
            if tense != "now" and (a["rescheduled_from"] or (tense == "past" and a["status"] == "booked")):
                return True
    wos = {w["work_order_id"] for w in state.get("work_orders", []) if w["customer_id"] in ids}
    approvals = _new_approvals(state) if tense == "now" else [a for a in state.get("repair_approvals", []) if a["status"] == "active"]
    if kind == "approved" and any(a["work_order_id"] in wos for a in approvals):
        return True
    return False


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
