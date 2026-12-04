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
    p = _property(db, args.get("property_id"))
    start = _day(args.get("start_date"), "start_date")
    end = _day(args.get("end_date") or args.get("start_date"), "end_date")
    if end < start:
        raise ToolError("end_date is before start_date.", category="invalid_input")
    if (end - start).days > 31:
        raise ToolError("Ask for at most 31 nights at a time.", category="invalid_input")
    types = db.query("SELECT * FROM room_types WHERE property_id = ? ORDER BY room_type_id", [p["property_id"]])
    if args.get("room_type_id"):
        types = [t for t in types if t["room_type_id"] == args["room_type_id"]]
        if not types:
            raise ToolError(f"{args['room_type_id']} is not a room type at {p['property_id']}.", category="not_found")
    out = []
    d = start
    while d <= end:
        night = d.isoformat()
        for t in types:
            inv = db.one("SELECT * FROM room_inventory WHERE room_type_id = ? AND night = ?", [t["room_type_id"], night])
            if inv is None:
                out.append({"night": night, "room_type_id": t["room_type_id"], "available": 0, "note": "beyond the inventory horizon"})
                continue
            blocks = _blocks(db, p, t["room_type_id"], night)
            out.append({
                "night": night, "room_type_id": t["room_type_id"], "accessible": bool(t["accessible"]),
                "available": max(0, _available(db, p, t["room_type_id"], night)),
                "flexible_rate_cents": inv["rate_cents"], "currency": "USD",
                "out_of_sale": [{"event_id": b["event_id"], "kind": b["kind"], "units": b["units"], "summary": b["summary"]} for b in blocks],
            })
        d += timedelta(days=1)
    return {"property_id": p["property_id"], "nights": out}
