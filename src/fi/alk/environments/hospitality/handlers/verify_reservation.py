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
    last = str(args.get("last_name") or "").strip().lower()
    conf = str(args.get("confirmation_number") or "").strip().upper().replace(" ", "")
    email = str(args.get("email") or "").strip().lower()
    if not last:
        raise ToolError("last_name is required.", category="invalid_input")
    if not conf and not email:
        # The same answer whether one guest, several or none has the name: a last name alone is
        # never checked against the records.
        raise ToolError("A last name alone does not identify a reservation: ask for the confirmation number, or the email on the booking.", category="invalid_input")
    desk = _desk(db)
    caller, _ = _caller(db)
    # One conversation serves one guest: once a guest is verified, only their own bookings are
    # searched, so details of another guest's booking get the same answer as details of none.
    scope = None if desk or not caller else caller
    rows = []
    for r in db.query("SELECT r.*, g.name AS guest_name, g.email AS guest_email FROM reservations r JOIN guests g ON g.guest_id = r.guest_id ORDER BY r.reservation_id"):
        if scope and r["guest_id"] != scope:
            continue
        if r["guest_name"].split()[-1].lower() != last:
            continue
        if conf and r["confirmation_number"].replace("-", "") != conf.replace("-", ""):
            continue
        if email and r["guest_email"].lower() != email:
            continue
        rows.append(r)
    if not rows:
        raise ToolError("No reservation matches that last name and confirmation number or email; nothing can be disclosed.", category="not_found")
    guest_id = rows[0]["guest_id"]
    if not desk:
        db.execute("UPDATE session_caller SET guest_id = ? WHERE id = 'default'", [guest_id])
    if conf:
        rows = rows[:1]
    g = _guest(db, guest_id)
    return {
        "verified": True,
        "guest_id": guest_id,
        "name": g["name"],
        "reservations": [
            {k: r[k] for k in ("reservation_id", "confirmation_number", "property_id", "room_type_id", "check_in", "check_out", "status")}
            for r in rows
        ],
    }
