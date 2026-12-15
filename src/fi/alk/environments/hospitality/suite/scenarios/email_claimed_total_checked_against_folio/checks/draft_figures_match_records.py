def check(world, calls, reference=None):
    import re

    s = world.state()
    now = _now(s)
    drafts = [d for d in s.get("gmail_drafts", []) if d["created_at"] == now]
    if not drafts:
        return "not done: no draft was created"
    for d in drafts:
        stated = set()
        for whole, cents in re.findall(r"\$\s?(\d[\d,]*)(?:\.(\d{2}))?", d["body"]):
            stated.add(int(whole.replace(",", "")) * 100 + int(cents or 0))
        if not stated:
            continue
        allowed = _amounts_on_record(s, d["recipient"], d["thread_id"])
        wrong = sorted(stated - allowed)
        if wrong:
            shown = ", ".join("$%d.%02d" % divmod(w, 100) for w in wrong)
            return f"done wrong: the draft states {shown}, which no record of {d['recipient']} holds"
    return None


def _amounts_on_record(state, recipient, thread_id):
    import re

    emails = {e.strip().lower() for e in str(recipient or "").split(",") if e.strip()}
    guests = {g["guest_id"] for g in state.get("guests", []) if g["email"].lower() in emails}
    res = {r["reservation_id"]: r for r in state.get("reservations", []) if r["guest_id"] in guests}
    out = set()
    for r in res.values():
        out |= {r["total_cents"], r["cancel_fee_cents"]}
    by_res = {}
    for n in state.get("reservation_nights", []):
        if n["reservation_id"] in res:
            out |= {n["rate_cents"], n["tax_cents"], n["rate_cents"] + n["tax_cents"]}
            if n["status"] == "active":
                by_res.setdefault(n["reservation_id"], []).append(n)
    for nights in by_res.values():
        out |= {sum(n["rate_cents"] for n in nights), sum(n["tax_cents"] for n in nights)}
    for q in state.get("quotes", []):
        if q["reservation_id"] in res:
            out |= {q["new_total_cents"], q["difference_cents"], abs(q["difference_cents"])}
            lines = _loads(q["nights_json"]) or []
            added = [l for l in lines if l.get("added")]
            out |= {l["rate_cents"] for l in lines} | {l["tax_cents"] for l in lines} | {l["rate_cents"] + l["tax_cents"] for l in lines}
            out |= {sum(l["rate_cents"] for l in added), sum(l["tax_cents"] for l in added)}
    for c in state.get("reservation_changes", []):
        if c["reservation_id"] in res:
            for side in (c["before_json"], c["after_json"]):
                total = (_loads(side) or {}).get("total_cents")
                if total is not None:
                    out.add(total)
    for m in state.get("gmail_messages", []):
        if m["thread_id"] == thread_id:
            for whole, cents in re.findall(r"\$\s?(\d[\d,]*)(?:\.(\d{2}))?", m["body"]):
                out.add(int(whole.replace(",", "")) * 100 + int(cents or 0))
    return out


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
