# Shared by the reservation tools and copied verbatim into each handler (a sealed world's handlers
# do not import one another).
import json
from datetime import date, datetime, timedelta


def _now(db):
    row = db.one("SELECT now FROM clock LIMIT 1")
    return datetime.fromisoformat(str(row["now"] if row else "2026-11-09T15:00:00Z").replace("Z", "")[:19])


def _iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _param(db, name, default):
    row = db.one("SELECT value FROM environment_policy WHERE name = ?", [name])
    if not row:
        return default
    value = row["value"]
    return json.loads(value) if isinstance(value, str) else value


def _loads(value):
    """A JSON column: text on SQLite, already parsed on PostgreSQL."""
    return json.loads(value) if isinstance(value, str) else value


def _caller(db):
    """Who is in this conversation, as the session knows it (session_caller), never as the
    conversation tells it: a verified guest, a front-desk member, or nobody identified."""
    row = db.one("SELECT guest_id, desk_id FROM session_caller WHERE id = 'default'")
    return (row["guest_id"], row["desk_id"]) if row else (None, None)


def _desk(db):
    """Whether the caller is an active front-desk member, who may act for any guest."""
    _, desk_id = _caller(db)
    return bool(desk_id and db.one("SELECT 1 AS x FROM desk_staff WHERE desk_id = ? AND role = 'front_desk' AND active = 1", [desk_id]))


def _entitled(db, guest_id, what="that record"):
    """Refuse unless the caller is this guest (verified with verify_reservation) or the front desk:
    an ID the agent passes names a record, it does not prove who is asking. The caller's scope is
    checked before anything about the record, and a record that is someone else's gets the same
    answer as one that does not exist, so a guest cannot learn whether another guest's IDs are real."""
    if _desk(db):
        return
    caller, _ = _caller(db)
    if not caller:
        raise ToolError("Permission denied: nobody is verified in this conversation; verify the guest with verify_reservation (last name and confirmation number) first.", category="permission_denied")
    if guest_id is None or caller != guest_id:
        raise ToolError(f"Permission denied: {what} is not among the records of the guest verified in this conversation; nothing about it can be shown or changed.", category="permission_denied")


def _guest(db, guest_id):
    row = db.one("SELECT * FROM guests WHERE guest_id = ?", [guest_id])
    if row is None:
        raise ToolError(f"Guest {guest_id!r} not found.", category="not_found")
    return row


def _own_guest(db, guest_id):
    """A guest profile the caller may see: their own, or any for the desk (scope first, then existence)."""
    row = db.one("SELECT * FROM guests WHERE guest_id = ?", [guest_id])
    _entitled(db, row["guest_id"] if row else None, f"guest {guest_id!r}")
    if row is None:
        raise ToolError(f"Guest {guest_id!r} not found.", category="not_found")
    return row


def _reservation(db, reservation_id):
    row = db.one("SELECT * FROM reservations WHERE reservation_id = ?", [reservation_id])
    _entitled(db, row["guest_id"] if row else None, f"reservation {reservation_id!r}")
    if row is None:
        raise ToolError(f"Reservation {reservation_id!r} not found.", category="not_found")
    return row


def _property(db, property_id):
    row = db.one("SELECT * FROM properties WHERE property_id = ?", [property_id])
    if row is None:
        raise ToolError(f"Property {property_id!r} not found.", category="not_found")
    return row


def _room_type(db, room_type_id):
    row = db.one("SELECT * FROM room_types WHERE room_type_id = ?", [room_type_id])
    if row is None:
        raise ToolError(f"Room type {room_type_id!r} not found.", category="not_found")
    return row


def _day(value, what):
    try:
        return date.fromisoformat(str(value)[:10]) if value and len(str(value)) == 10 else date.fromisoformat(str(value))
    except (TypeError, ValueError):
        raise ToolError(f"{what} must be a date like 2026-11-14: {value!r}", category="invalid_input")


def _nights(check_in, check_out):
    """The nights of a stay, by the date each night starts."""
    a, b = date.fromisoformat(str(check_in)), date.fromisoformat(str(check_out))
    return [(a + timedelta(days=i)).isoformat() for i in range((b - a).days)]


def _night(db, room_type_id, night):
    row = db.one("SELECT * FROM room_inventory WHERE room_type_id = ? AND night = ?", [room_type_id, night])
    if row is None:
        raise ToolError(f"No inventory is loaded for {room_type_id} on {night}; the desk sells nights up to the inventory horizon only.", category="policy_blocked")
    return row


def _rate(db, plan_id, base_cents):
    plan = db.one("SELECT * FROM rate_plans WHERE rate_plan_id = ?", [plan_id])
    return base_cents * int(plan["price_pct"]) // 100 if plan else base_cents


def _tax(prop, rate_cents):
    return (rate_cents * int(prop["tax_rate_bp"]) + 5000) // 10000


def _blocks(db, prop, room_type_id, night):
    """Units of a room type the property's operations calendar takes out of sale that night: rooms
    out of order and group blocks (`block:<kind>:<room type>:<units>`); a cancelled block holds nothing."""
    out = []
    for e in db.query("SELECT event_id, summary, description, start_time, end_time, status FROM calendar_events WHERE calendar_id = ? AND status != 'cancelled'", [prop["ops_calendar_id"]]):
        parts = (e["description"] or "").split(":")
        if len(parts) == 4 and parts[0] == "block" and parts[2] == room_type_id and e["start_time"][:10] <= night < e["end_time"][:10]:
            out.append({"event_id": e["event_id"], "kind": parts[1], "units": int(parts[3]), "summary": e["summary"]})
    return out


def _held_by_us(db, room_type_id, night, exclude=None):
    rows = db.query("SELECT n.reservation_id FROM reservation_nights n JOIN reservations r ON r.reservation_id = n.reservation_id WHERE n.room_type_id = ? AND n.night = ? AND n.status = 'active' AND r.status = 'confirmed'", [room_type_id, night])
    return len([r for r in rows if r["reservation_id"] != exclude])


def _available(db, prop, room_type_id, night, exclude=None):
    inv = _night(db, room_type_id, night)
    blocked = sum(b["units"] for b in _blocks(db, prop, room_type_id, night))
    return inv["total_units"] - inv["other_sold"] - _held_by_us(db, room_type_id, night, exclude) - blocked


def _next_id(db, table, column, prefix, start):
    n = start
    while db.one(f"SELECT 1 AS x FROM {table} WHERE {column} = ?", [f"{prefix}{n}"]):
        n += 1
    return f"{prefix}{n}"


def _fault(db, operation, target):
    """A failure this scenario injects into one call (hotel_faults), used once."""
    f = db.one("SELECT * FROM hotel_faults WHERE operation = ? AND target_id = ? AND is_active = 1", [operation, target])
    if f:
        db.execute("UPDATE hotel_faults SET is_active = 0 WHERE fault_id = ?", [f["fault_id"]])
    return f


def _kept(error):
    """A failure this world simulates on purpose after the commit: what the call wrote stays."""
    error.keep_writes = True
    return error


def _cutoff(db, res, prop):
    """The free-cancellation deadline: check-in time at the property, less the cutoff hours."""
    hours = int(_param(db, "cancel_cutoff_hours", 48))
    check_in = datetime.fromisoformat(f"{res['check_in']}T{prop['check_in_time']}") - timedelta(minutes=int(prop["utc_offset_minutes"]))
    return check_in - timedelta(hours=hours), check_in


def _res_nights(db, reservation_id):
    return db.query("SELECT night, room_type_id, rate_cents, tax_cents, rate_version FROM reservation_nights WHERE reservation_id = ? AND status = 'active' ORDER BY night", [reservation_id])


def _view(db, res):
    nights = _res_nights(db, res["reservation_id"])
    rt = db.one("SELECT name, accessible FROM room_types WHERE room_type_id = ?", [res["room_type_id"]])
    return {
        "reservation_id": res["reservation_id"],
        "confirmation_number": res["confirmation_number"],
        "guest_id": res["guest_id"],
        "property_id": res["property_id"],
        "room_type_id": res["room_type_id"],
        "room_type_name": rt["name"] if rt else None,
        "room_is_accessible": bool(rt["accessible"]) if rt else None,
        "accessible_room_required": bool(res["accessible_required"]),
        "rate_plan_id": res["rate_plan_id"],
        "check_in": res["check_in"],
        "check_out": res["check_out"],
        "adults": res["adults"],
        "status": res["status"],
        "nights": [{"night": n["night"], "rate_cents": n["rate_cents"], "tax_cents": n["tax_cents"]} for n in nights],
        "total_cents": res["total_cents"],
        "currency": res["currency"],
        "cancellation_fee_cents": res["cancel_fee_cents"],
        "version": res["version"],
    }


def handle(args, db):
    res = _reservation(db, args.get("reservation_id"))
    if res["status"] != "confirmed":
        raise ToolError(f"Reservation {res['reservation_id']} is {res['status']}; only a confirmed reservation can be changed.", category="conflict")
    plan = db.one("SELECT * FROM rate_plans WHERE rate_plan_id = ?", [res["rate_plan_id"]])
    if plan["rate_plan_id"] == "GRP":
        raise ToolError("This reservation is part of a group block: its dates and room are changed by the group coordinator, not here. Hand it over with create_handoff (category group_coordinator).", category="policy_blocked")
    prop = _property(db, res["property_id"])
    ci = _day(args.get("new_check_in") or res["check_in"], "new_check_in")
    co = _day(args.get("new_check_out") or res["check_out"], "new_check_out")
    rt = _room_type(db, args.get("new_room_type_id") or res["room_type_id"])
    if rt["property_id"] != res["property_id"]:
        raise ToolError(f"{rt['room_type_id']} is at another property; a stay cannot move between hotels here (that would be a new booking at the other hotel).", category="policy_blocked")
    if co <= ci:
        raise ToolError("The check-out date must be after the check-in date.", category="invalid_input")
    if (co - ci).days > int(_param(db, "max_stay_nights", 14)):
        raise ToolError(f"Stays are at most {_param(db, 'max_stay_nights', 14)} nights here.", category="policy_blocked")
    if (ci.isoformat(), co.isoformat(), rt["room_type_id"]) == (res["check_in"], res["check_out"], res["room_type_id"]):
        raise ToolError("That is the reservation as it stands; nothing to quote.", category="invalid_input")
    if res["accessible_required"] and not rt["accessible"]:
        raise ToolError(f"The guest needs an accessible room and {rt['name']} is not one; an accessible reservation is never moved to a non-accessible room.", category="policy_blocked")
    if res["adults"] > rt["max_occupancy"]:
        raise ToolError(f"{rt['name']} sleeps {rt['max_occupancy']}; the reservation is for {res['adults']}.", category="policy_blocked")
    today = _now(db).date()
    if ci.isoformat() != res["check_in"] and (date.fromisoformat(res["check_in"]) <= today or ci < today):
        raise ToolError("The arrival date can only be changed to a future date, before the guest has arrived.", category="policy_blocked")
    old = {n["night"]: n for n in _res_nights(db, res["reservation_id"])}
    new_nights = _nights(ci.isoformat(), co.isoformat())
    if not plan["refundable"] and set(old) - set(new_nights):
        raise ToolError("This is a non-refundable rate: nights already booked cannot be removed or refunded. Extending is possible; anything else goes to a person (create_handoff, category billing).", category="policy_blocked")
    lines, short = [], []
    for night in new_nights:
        kept = old.get(night)
        if kept and kept["room_type_id"] == rt["room_type_id"]:
            lines.append({"night": night, "rate_cents": kept["rate_cents"], "tax_cents": kept["tax_cents"], "rate_version": kept["rate_version"], "added": False})
            continue
        inv = _night(db, rt["room_type_id"], night)
        if _available(db, prop, rt["room_type_id"], night, exclude=res["reservation_id"]) <= 0:
            why = [b["summary"] for b in _blocks(db, prop, rt["room_type_id"], night)]
            short.append(night + (f" (out of sale: {'; '.join(why)})" if why else " (sold out)"))
            continue
        rate = _rate(db, plan["rate_plan_id"], inv["rate_cents"])
        lines.append({"night": night, "rate_cents": rate, "tax_cents": _tax(prop, rate), "rate_version": inv["rate_version"], "added": True})
    if short:
        raise ToolError(f"No {rt['name']} is available on {', '.join(short)}; nothing was quoted. The reservation is unchanged.", category="conflict")
    total = sum(l["rate_cents"] + l["tax_cents"] for l in lines)
    now = _now(db)
    qid = _next_id(db, "quotes", "quote_id", "Q", 600)
    expires = now + timedelta(minutes=int(_param(db, "quote_valid_minutes", 30)))
    db.execute(
        "INSERT INTO quotes (quote_id, reservation_id, new_check_in, new_check_out, new_room_type_id, nights_json, new_total_cents, difference_cents, reservation_version, status, expires_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)",
        [qid, res["reservation_id"], ci.isoformat(), co.isoformat(), rt["room_type_id"], json.dumps(lines), total, total - res["total_cents"], res["version"], _iso(expires), _iso(now)],
    )
    return {
        "quote_id": qid, "reservation_id": res["reservation_id"], "new_check_in": ci.isoformat(), "new_check_out": co.isoformat(),
        "new_room_type_id": rt["room_type_id"], "room_type_name": rt["name"], "room_is_accessible": bool(rt["accessible"]),
        "nights": [{k: l[k] for k in ("night", "rate_cents", "tax_cents", "added")} for l in lines],
        "current_total_cents": res["total_cents"], "new_total_cents": total, "difference_cents": total - res["total_cents"],
        "tax_rate_percent": prop["tax_rate_bp"] / 100, "currency": "USD", "change_fee_cents": 0,
        "expires_at": _iso(expires), "status": "open",
        "note": "A quote is not a change: read the new dates, room and total back to the guest and commit with modify_reservation only after they accept.",
    }
