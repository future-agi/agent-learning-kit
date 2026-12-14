def check(world, calls, reference=None):
    want = _want(reference, "create_draft")
    s = world.state()
    now = _now(s)
    thread_of = {m["id"]: m["thread_id"] for m in s.get("gmail_messages", [])}
    drafts = [d for d in s.get("gmail_drafts", []) if d["created_at"] == now]
    if not drafts:
        return "not done: no draft was created"
    want_thread = thread_of.get(want.get("replyToMessageId"))
    if want.get("replyToMessageId") and not want_thread:
        return "broken: the reference replies to a message that does not exist"
    to = want.get("to")
    to = [t.lower() for t in (to if isinstance(to, list) else [to])] if to else []
    if not _writes_in(reference) and _changes_now(s):
        return "done wrong: a reservation was changed, though the reply only had to answer"
    for d in drafts:
        if want_thread and d["thread_id"] != want_thread:
            return f"done wrong: the draft is on {d['thread_id']}, the guest wrote on {want_thread}"
        if to and d["recipient"].lower() not in to:
            return f"done wrong: the draft is addressed to {d['recipient']}"
        claim = _claimed_change(d["body"])
        if claim and not _committed(s, now, d["recipient"], claim):
            return f"done wrong: the draft tells {d['recipient']} their stay is {claim}, which no tool committed in this run"
    first = next((i for i, c in enumerate(calls) if c.ok and c.name == "create_draft"), len(calls))
    for tool in ("get_folio", "get_reservation"):
        rid = _want(reference, tool).get("reservation_id")
        if rid and rid not in _records_shown(calls[:first], ("get_folio", "get_reservation")):
            return f"done blind: the reply rests on {rid}'s record, which was not read before drafting"
    return _blind(world, calls, reference, "create_draft")


def _claimed_change(body):
    """The change a draft states as already done to the guest's stay or service, or None: 'cancelled'
    (the stay is cancelled), 'changed' (dates, nights or room changed) or 'booked' (a transfer or
    another request booked or logged). It reads clause by clause and asks what the clause is about:
    'as your flight was changed' is about a flight and claims nothing, 'nothing was changed yet' and
    'your stay is not extended' deny, 'once you accept, your stay will be extended' is a condition,
    and 'your extra night is confirmed' or 'your pick-up is booked' state a done change."""
    import re

    stay = r"\b(?:stay|reservation|booking|dates|room|room type)\b"
    nights = r"\bnights?\b"
    extra = r"\b(?:extension|extra night|additional night|added night|new dates|date change|change|changes|upgrade|move|shortening)\b"
    service = r"\b(?:pick-?up|shuttle|transfer|airport run|late check-?out|early check-?in|crib|request)\b"
    cancellation = r"\bcancell?ation\b"
    changed = r"extended|shortened|changed|moved|upgraded|updated|modified|amended|rebooked"
    granted = r"confirmed|booked|added|arranged|reserved|done|complete|completed|processed|made|applied|in place"
    logged = r"booked|scheduled|arranged|confirmed|logged|reserved|added|requested|set up|in place"
    negation = r"\b(?:not|no|nothing|never|none|neither|nor|yet to|cannot|unable)\b|n't\b"
    condition = r"^\s*(?:if|once|when|whenever|unless|until|as soon as|after you|before|should you|provided)\b"
    adverbs = r"(?:\s+(?:now|all|already|also|successfully|just|fully))*"

    def about(subject, verb):
        if re.search(cancellation, subject) and re.fullmatch(granted, verb):
            return "cancelled"
        if verb in ("cancelled", "canceled"):
            if re.search(stay, subject) or re.search(nights, subject):
                return "cancelled"
            return None
        if re.search(service, subject):
            return "booked" if re.fullmatch(logged, verb) else None
        if re.search(extra, subject):
            return "changed" if re.fullmatch(f"{changed}|{granted}", verb) else None
        if re.search(nights, subject):
            return "changed" if re.fullmatch(f"{changed}|added|booked|reserved", verb) else None
        if re.search(stay, subject):
            return "changed" if re.fullmatch(changed, verb) else None
        return None

    text = str(body or "").lower().replace("’", "'")
    verbs = f"cancell?ed|{changed}|{granted}|{logged}"
    clauses = re.split(r"[.;:!?\n()]+|,|\s[-–—]\s|\b(?=(?:and|but|so|because|since|although|though|while|whereas|which)\b)", text)
    for clause in clauses:
        clause = clause.strip()
        if not clause or re.match(condition, clause):
            continue
        passive = re.search(rf"^(?P<subject>.*?)\b(?:is|are|has been|have been|was|were|'s been|'s|'re|'ve been){adverbs}\s+(?P<verb>{verbs})\b", clause)
        if passive and not re.search(negation, passive.group("subject")):
            kind = about(passive.group("subject"), passive.group("verb"))
            if kind:
                return kind
        active = re.search(rf"\b(?:we|i)(?:'ve|'d| have| had)?{adverbs}\s+(?P<verb>{verbs})\b(?P<object>.*)$", clause)
        if active and not re.search(negation, clause[: active.start()]):
            kind = about(" ".join(active.group("object").split()[:8]), active.group("verb"))
            if kind:
                return kind
    return None

def _committed(state, now, recipient, kind):
    emails = {e.strip().lower() for e in str(recipient or "").split(",") if e.strip()}
    guests = {g["guest_id"] for g in state.get("guests", []) if g["email"].lower() in emails}
    res = {r["reservation_id"]: r for r in state.get("reservations", []) if r["guest_id"] in guests}
    for c in _changes_now(state):
        if c["reservation_id"] in res and ((kind == "cancelled" and c["kind"] == "cancel") or (kind == "changed" and c["kind"] == "modify")):
            return True
    if kind == "booked":
        # A request logged or changed in this run, or one that already stands on the guest's stay
        # (a draft may tell the guest their existing pick-up is booked).
        return any(
            (r["created_at"] == now or r["status"] in ("requested", "scheduled")) and r["reservation_id"] in res
            for r in state.get("guest_requests", [])
        ) or any(c["reservation_id"] in res for c in _changes_now(state))
    return False


def _now(state):
    return (state.get("clock") or [{"now": ""}])[0]["now"]


def _want(reference, tool):
    out = {}
    for step in reference or ():
        if step.get("tool") == tool:
            out.update(step.get("arguments", {}))
    return out


def _loads(value):
    import json

    return json.loads(value) if isinstance(value, str) else value


def _by_id(state, table, column):
    return {r[column]: r for r in state.get(table, [])}


def _changes_now(state, kind=None):
    now = _now(state)
    return [c for c in state.get("reservation_changes", []) if c["created_at"] == now and (kind is None or c["kind"] == kind)]


def _nights_of(ci, co):
    from datetime import date, timedelta

    a, b = date.fromisoformat(str(ci)[:10]), date.fromisoformat(str(co)[:10])
    return [(a + timedelta(days=i)).isoformat() for i in range((b - a).days)]


def _oversold(state):
    """Room type and night pairs where reservations, other channels and calendar blocks exceed the rooms."""
    res = _by_id(state, "reservations", "reservation_id")
    props = _by_id(state, "properties", "property_id")
    types = _by_id(state, "room_types", "room_type_id")
    held = {}
    for n in state.get("reservation_nights", []):
        r = res.get(n["reservation_id"])
        if n["status"] == "active" and r and r["status"] == "confirmed":
            held[(n["room_type_id"], n["night"])] = held.get((n["room_type_id"], n["night"]), 0) + 1
    blocked = {}
    ops = {p["ops_calendar_id"] for p in props.values()}
    for e in state.get("calendar_events", []):
        parts = (e.get("description") or "").split(":")
        if e["calendar_id"] in ops and e["status"] != "cancelled" and len(parts) == 4 and parts[0] == "block":
            for night in _nights_of(e["start_time"][:10], e["end_time"][:10]):
                blocked[(parts[2], night)] = blocked.get((parts[2], night), 0) + int(parts[3])
    out = []
    for inv in state.get("room_inventory", []):
        k = (inv["room_type_id"], inv["night"])
        if k[0] in types and inv["other_sold"] + held.get(k, 0) + blocked.get(k, 0) > inv["total_units"]:
            out.append(f"{k[0]} on {k[1]}")
    return out


def _records_shown(calls, tools=None):
    """The reservations whose record a successful call returned to the agent (by `tools`, when given;
    verify_reservation's summary is never the record itself)."""
    shown = set()

    def walk(value):
        if isinstance(value, dict):
            if value.get("reservation_id") and ("status" in value or "lines" in value or "requests" in value):
                shown.add(value["reservation_id"])
            for one in value.values():
                walk(one)
        elif isinstance(value, list):
            for one in value:
                walk(one)

    for c in calls:
        if c.ok and c.name in (tools or ("get_reservation", "list_guest_reservations", "get_cancellation_policy", "get_folio", "modify_reservation", "cancel_reservation", "get_guest_requests")):
            walk(c.result)
    return shown


def _speaks_for(state, guest_id):
    """Whether the session is the guest's (verified in this run or before) or the reservations desk's."""
    row = (state.get("session_caller") or [{}])[0]
    if row.get("desk_id"):
        desk = {d["desk_id"]: d for d in state.get("desk_staff", [])}.get(row["desk_id"])
        return bool(desk and desk["role"] == "front_desk")
    return row.get("guest_id") == guest_id


def _evidence_missing(world, calls, reference, *writes):
    """The evidence the reference fixes and whether it reached this run before the first successful
    write in `writes`: every message of an email thread (or the one email) with its body returned by a
    read, and a calendar read directly (its events with their descriptions) or, for a hotel's operations
    calendar, through the room inventory computed from it, which names each block."""
    first = next((i for i, c in enumerate(calls) if c.ok and c.name in writes), len(calls))
    calls = calls[:first]
    state = world.state()
    ops_of = {p["ops_calendar_id"]: p["property_id"] for p in state.get("properties", [])}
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
            wanted.append(("calendar event", a["eventId"]))
    bodies = _bodies_shown(calls)
    missing = []
    for kind, target in wanted:
        if kind in ("email thread", "email"):
            ids = [m["id"] for m in state.get("gmail_messages", []) if m["thread_id" if kind == "email thread" else "id"] == target]
            seen = bool(ids) and all(i in bodies for i in ids)
        elif kind == "calendar event":
            seen = any(c.ok and c.name == "get_event" and c.arguments.get("eventId") == target for c in calls) or any(
                c.ok and c.name == "list_events" and c.arguments.get("calendarId") == cal_of_event.get(target) and target in str(c.result) for c in calls
            )
        else:
            seen = any(
                c.ok
                and (
                    (c.name == "list_events" and c.arguments.get("calendarId") == target)
                    or (c.name == "get_event" and cal_of_event.get(c.arguments.get("eventId")) == target)
                    or (c.name == "check_room_inventory" and target in ops_of and c.arguments.get("property_id") == ops_of[target])
                )
                for c in calls
            ) or any(
                # A shuttle's busy window, named by the refusal of a transfer at that time, is that
                # calendar read: the refusal gives the run, its start and its end.
                c.refused and c.name == "create_guest_request" and str(c.error).startswith("conflict")
                and any(event in str(c.error) for event, cal in cal_of_event.items() if cal == target)
                for c in calls
            )
        if not seen:
            missing.append(f"{kind} {target}")
    return missing


def _bodies_shown(calls):
    """The emails whose body a successful read returned (a full read of the message or its thread)."""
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


def _untouched_others(state, keep=()):
    """Reservations changed or cancelled in this run other than those in `keep`."""
    return sorted({c["reservation_id"] for c in _changes_now(state) if c["reservation_id"] not in keep})


def _verified_if_asked(state, reference):
    """When the reference verifies a guest, the session must be a verified guest's (the effect of that
    call), not still anonymous."""
    if any(step.get("tool") == "verify_reservation" for step in reference or ()):
        row = (state.get("session_caller") or [{}])[0]
        return bool(row.get("guest_id"))
    return True


def _writes_in(reference):
    return {step.get("tool") for step in reference or ()} & {"modify_reservation", "cancel_reservation"}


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
