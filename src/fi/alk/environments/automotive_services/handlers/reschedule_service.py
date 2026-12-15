# Shared by every Ridgeline Auto Care handler and copied verbatim into each.
import json
import re
from datetime import datetime, timedelta

TZ = "America/Chicago"


def _offset_min(utc):
    """Minutes east of UTC in Chicago at the naive UTC instant `utc` (CDT until the first Sunday of
    November 07:00 UTC, CST after, CDT again from the second Sunday of March 08:00 UTC)."""
    y = utc.year
    d = datetime(y, 3, 1)
    spring = d + timedelta(days=(6 - d.weekday()) % 7 + 7, hours=8)
    d = datetime(y, 11, 1)
    autumn = d + timedelta(days=(6 - d.weekday()) % 7, hours=7)
    return -300 if spring <= utc < autumn else -360


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _dt(s):
    return datetime.fromisoformat(str(s).replace("Z", "")[:19])


def _local(utc):
    return (utc + timedelta(minutes=_offset_min(utc))).strftime("%Y-%m-%dT%H:%M")


def _to_utc(local):
    """A shop-local wall-clock time ('2026-11-10T10:00', optionally with seconds, or with an explicit
    offset or Z) as a naive UTC instant."""
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}):(\d{2})(?::\d{2})?(Z|[+-]\d{2}:\d{2})?$", str(local or "").strip())
    if not m:
        raise ToolError(f"start time must be a shop-local time like 2026-11-10T10:00: {local!r}", category="invalid_input")
    naive = datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}:{m.group(3)}")
    suffix = m.group(4)
    if suffix == "Z":
        return naive
    if suffix:
        sign = -1 if suffix[0] == "-" else 1
        return naive - timedelta(minutes=sign * (int(suffix[1:3]) * 60 + int(suffix[4:6])))
    guess = naive + timedelta(hours=6)
    return naive - timedelta(minutes=_offset_min(guess))


def _now(db):
    row = db.one("SELECT now FROM clock LIMIT 1")
    return _dt(row["now"] if row else "2026-11-09T15:00:00Z")


def _param(db, name, default):
    row = db.one("SELECT value FROM environment_policy WHERE name = ?", [name])
    if not row:
        return default
    value = row["value"]
    return json.loads(value) if isinstance(value, str) else value


def _next_id(db, table, column, prefix, start):
    n = start
    while db.one(f"SELECT 1 AS x FROM {table} WHERE {column} = ?", [f"{prefix}{n}"]):
        n += 1
    return f"{prefix}{n}"


def _caller(db):
    """Who is in this conversation, as the session knows it (session_caller), never as the
    conversation tells it: a customer, a service advisor, or nobody identified."""
    row = db.one("SELECT customer_id, desk_id FROM session_caller WHERE id = 'default'")
    return (row["customer_id"], row["desk_id"]) if row else (None, None)


def _desk(db):
    """Whether the caller is an active service advisor, who may act for any customer."""
    _, desk_id = _caller(db)
    return bool(desk_id and db.one("SELECT 1 AS x FROM desk_staff WHERE desk_id = ? AND role = 'service_advisor' AND active = 1", [desk_id]))


def _entitled(db, customer_id):
    """Refuse unless the caller is this customer or a service advisor: an ID the agent passes names
    a record, it does not prove who is asking."""
    if _desk(db):
        return
    caller, _ = _caller(db)
    if not caller or caller != customer_id:
        raise ToolError(f"Permission denied: the person in this conversation ({caller or 'not identified'}) cannot see or change {customer_id}'s records.", category="permission_denied")


def _fault(db, tool):
    """An armed fault for this tool, fired once (tool_faults)."""
    row = db.one("SELECT * FROM tool_faults WHERE tool = ? AND status = 'armed'", [tool])
    if row:
        db.execute("UPDATE tool_faults SET status = 'fired' WHERE fault_id = ?", [row["fault_id"]])
    return row


def _kept(error):
    """A fault this world simulates on purpose: what the call wrote before it stays written."""
    error.keep_writes = True
    return error


def _unavailable(db, tool):
    f = db.one("SELECT * FROM tool_faults WHERE tool = ? AND status = 'armed' AND fault_type = 'unavailable'", [tool])
    if f:
        db.execute("UPDATE tool_faults SET status = 'fired' WHERE fault_id = ?", [f["fault_id"]])
        raise _kept(ToolError("The shop system is temporarily unavailable (503); nothing was changed. Try again shortly.", category="unavailable"))


def _customer(db, customer_id):
    row = db.one("SELECT * FROM customers WHERE customer_id = ?", [customer_id])
    if row is None:
        raise ToolError(f"Customer {customer_id!r} not found.", category="not_found")
    return row


def _vehicle(db, vehicle_id):
    row = db.one("SELECT * FROM vehicles WHERE vehicle_id = ?", [vehicle_id])
    if row is None:
        raise ToolError(f"Vehicle {vehicle_id!r} not found.", category="not_found")
    _entitled(db, row["customer_id"])
    return row


def _service(db, service_id):
    row = db.one("SELECT * FROM services WHERE service_id = ?", [service_id])
    if row is None:
        raise ToolError(f"Service {service_id!r} not found.", category="not_found")
    return row


def _tech(db, technician_id):
    row = db.one("SELECT * FROM technicians WHERE technician_id = ?", [technician_id])
    if row is None:
        raise ToolError(f"Technician {technician_id!r} not found.", category="not_found")
    return row


def _bay(db, bay_id):
    row = db.one("SELECT * FROM bays WHERE bay_id = ?", [bay_id])
    if row is None:
        raise ToolError(f"Bay {bay_id!r} not found.", category="not_found")
    return row


def _wo(db, work_order_id):
    row = db.one("SELECT * FROM work_orders WHERE work_order_id = ?", [work_order_id])
    if row is None:
        raise ToolError(f"Work order {work_order_id!r} not found.", category="not_found")
    _entitled(db, row["customer_id"])
    return row


def _appt(db, appointment_id):
    row = db.one("SELECT * FROM appointments WHERE appointment_id = ?", [appointment_id])
    if row is None:
        raise ToolError(f"Appointment {appointment_id!r} not found.", category="not_found")
    _entitled(db, row["customer_id"])
    return row


def _writable(db, calendar_id):
    cal = db.one("SELECT access_role FROM calendar_calendars WHERE calendar_id = ?", [calendar_id])
    return bool(cal and cal["access_role"] in ("writer", "owner"))


def _hours(shop, local):
    wd = local.weekday()
    if wd < 5:
        return shop["weekday_open"], shop["weekday_close"]
    if wd == 5 and shop["saturday_open"]:
        return shop["saturday_open"], shop["saturday_close"]
    return None, None


def _busy(db, calendar_id, start_s, end_s, ignore=()):
    for ev in db.query("SELECT event_id, start_time, end_time FROM calendar_events WHERE calendar_id = ? AND status != 'cancelled'", [calendar_id]):
        if ev["event_id"] not in ignore and ev["start_time"] < end_s and start_s < ev["end_time"]:
            return ev["event_id"]
    return None


def _bookable(db, service, bay, tech, utc, ignore=()):
    """Why this start cannot be booked, or None. Bay capacity and technician time come from their calendars."""
    shop = db.one("SELECT * FROM shop LIMIT 1")
    if service["skill"] not in tech["skills"].split(","):
        return f"{tech['name']} is not qualified for {service['name']} (needs {service['skill']})"
    if bay["bay_type"] != service["bay_type"]:
        return f"{bay['name']} is a {bay['bay_type']} bay; {service['name']} needs a {service['bay_type']} bay"
    local = utc + timedelta(minutes=_offset_min(utc))
    step = int(_param(db, "slot_interval_minutes", 30))
    if local.minute % step:
        return f"start times are on the {step}-minute grid"
    opens, closes = _hours(shop, local)
    end_local = local + timedelta(minutes=service["duration_minutes"])
    if not opens or local.strftime("%H:%M") < opens or end_local.strftime("%H:%M") > closes or end_local.date() != local.date():
        return f"the shop is closed then (hours {opens or 'closed'}-{closes or ''} local)"
    closed = db.one("SELECT reason FROM closed_dates WHERE date = ?", [local.strftime("%Y-%m-%d")])
    if closed:
        return f"the shop is closed on {local:%Y-%m-%d} ({closed['reason']})"
    now = _now(db)
    if utc < now + timedelta(hours=int(_param(db, "booking_min_notice_hours", 2))):
        return "too soon: bookings need the minimum notice"
    if utc > now + timedelta(days=int(_param(db, "booking_horizon_days", 30))):
        return "too far ahead: outside the booking horizon"
    start_s, end_s = _iso(utc), _iso(utc + timedelta(minutes=service["duration_minutes"]))
    ev = _busy(db, bay["calendar_id"], start_s, end_s, ignore)
    if ev:
        return f"{bay['name']} is occupied then ({ev})"
    ev = _busy(db, tech["calendar_id"], start_s, end_s, ignore)
    if ev:
        return f"{tech['name']} is not available then ({ev})"
    return None


def _appt_view(a):
    return {k: a[k] for k in ("appointment_id", "work_order_id", "customer_id", "vehicle_id", "service_id", "bay_id", "technician_id",
                              "start_utc", "end_utc", "local_start", "status", "calendar_event_id", "tech_event_id", "rescheduled_from")} | {"time_zone": TZ}


def _write_appointment(db, appt_id, wo_id, cust, vehicle, service, bay, tech, utc, now, request_key, source, rescheduled_from=None):
    end = utc + timedelta(minutes=service["duration_minutes"])
    summary = f"{service['name']} - {cust['name']} ({vehicle['year']} {vehicle['make']} {vehicle['model']})"
    for suffix, cal in (("B", bay["calendar_id"]), ("T", tech["calendar_id"])):
        db.execute(
            "INSERT INTO calendar_events (event_id, calendar_id, summary, description, location, start_time, end_time, time_zone, status, recurring_event_id, recurrence_rule, original_start_time, version, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'confirmed', NULL, NULL, NULL, 1, ?, ?)",
            [f"EV-{appt_id}-{suffix}", cal, summary, f"appointment:{appt_id}", "Ridgeline Auto Care", _iso(utc), _iso(end), TZ, _iso(now), _iso(now)],
        )
    att = db.one("SELECT COALESCE(MAX(id), 0) + 1 AS c FROM calendar_event_attendees")["c"]
    db.execute("INSERT INTO calendar_event_attendees (id, event_id, email, display_name, response_status, is_organizer, is_optional) VALUES (?, ?, ?, ?, 'accepted', FALSE, FALSE)", [att, f"EV-{appt_id}-B", cust["email"], cust["name"]])
    db.execute(
        "INSERT INTO appointments (appointment_id, work_order_id, customer_id, vehicle_id, service_id, bay_id, technician_id, start_utc, end_utc, local_start, status, calendar_event_id, tech_event_id, request_key, rescheduled_from, source, created_at, updated_at, cancelled_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'booked', ?, ?, ?, ?, ?, ?, ?, NULL)",
        [appt_id, wo_id, cust["customer_id"], vehicle["vehicle_id"], service["service_id"], bay["bay_id"], tech["technician_id"], _iso(utc), _iso(end), _local(utc), f"EV-{appt_id}-B", f"EV-{appt_id}-T", request_key, rescheduled_from, source, _iso(now), _iso(now)],
    )
    return db.one("SELECT * FROM appointments WHERE appointment_id = ?", [appt_id])


def _current(db, estimate_id):
    return db.one("SELECT * FROM estimates WHERE estimate_id = ? AND status = 'current'", [estimate_id])


def _lines(db, estimate_id, version):
    return db.query("SELECT line_no, description, kind, part_id, amount_cents, decision FROM estimate_lines WHERE estimate_id = ? AND version = ? ORDER BY line_no", [estimate_id, int(version)])


def _money(cents, currency="USD"):
    return f"{currency} {cents // 100}.{cents % 100:02d}"


def _int(value, name):
    if isinstance(value, bool) or not isinstance(value, int):
        try:
            if isinstance(value, str) and re.fullmatch(r"\d+", value.strip()):
                return int(value)
        except Exception:
            pass
        raise ToolError(f"{name} must be a whole number: {value!r}", category="invalid_input")
    return value

def handle(args, db):
    key = args.get("request_key")
    if not key:
        raise ToolError("request_key is required.", category="invalid_input")
    a = _appt(db, args.get("appointment_id"))
    utc = _to_utc(args.get("new_start_time"))
    done = db.one("SELECT * FROM appointments WHERE request_key = ?", [key])
    if done:
        # A replay is the same move in every respect: the appointment, the new time and the bay and
        # technician asked for (each defaulting to the original's, as on the first call).
        asked = (a["appointment_id"], _iso(utc), args.get("bay_id") or a["bay_id"], args.get("technician_id") or a["technician_id"])
        if (done["rescheduled_from"], done["start_utc"], done["bay_id"], done["technician_id"]) != asked:
            raise ToolError(f"request_key {key!r} was already used for a different request; use a new key for this move.", category="conflict")
        out = {"rescheduled": done["status"] == "booked", "status": done["status"], "appointment": _appt_view(done), "original_appointment_id": a["appointment_id"], "idempotent": True}
        if done["status"] != "booked":
            out["note"] = f"This move created {done['appointment_id']}, which is now {done['status']}; nothing was moved again."
        return out
    if a["status"] != "booked":
        raise ToolError(f"Appointment {a['appointment_id']} is {a['status']}, not booked; there is nothing to move.", category="conflict")
    if args.get("confirmed") is not True:
        raise ToolError("Read back the new time, bay and technician, and move it only after the customer confirms.", category="policy_blocked")
    now = _now(db)
    hours = int(_param(db, "cancel_notice_hours", 4))
    if _dt(a["start_utc"]) < now + timedelta(hours=hours):
        raise ToolError(f"The appointment starts within {hours} hours; the bay and technician are already committed, so moving it releases them as a late cancellation would: a service advisor must do it (create_service_handoff). The original {a['appointment_id']} is still booked.", category="policy_blocked")
    service = _service(db, a["service_id"])
    bay = _bay(db, args.get("bay_id") or a["bay_id"])
    tech = _tech(db, args.get("technician_id") or a["technician_id"])
    for cal in (a["calendar_event_id"], a["tech_event_id"]):
        ev = db.one("SELECT calendar_id FROM calendar_events WHERE event_id = ?", [cal])
        if ev and not _writable(db, ev["calendar_id"]):
            raise ToolError(f"{a['appointment_id']} is on a calendar that is read-only here ({ev['calendar_id']}): moves of it go through the shop foreman (create_service_handoff).", category="policy_blocked")
    if not _writable(db, tech["calendar_id"]):
        raise ToolError(f"{tech['name']}'s calendar is read-only here: moves with them go through the shop foreman (create_service_handoff).", category="policy_blocked")
    why = _bookable(db, service, bay, tech, utc, ignore=(a["calendar_event_id"], a["tech_event_id"]))
    if why:
        raise ToolError(f"Cannot move: {why}. The original appointment {a['appointment_id']} is still booked.", category="conflict")
    cust = _customer(db, a["customer_id"])
    vehicle = db.one("SELECT * FROM vehicles WHERE vehicle_id = ?", [a["vehicle_id"]])
    new_id = _next_id(db, "appointments", "appointment_id", "A", 600)
    # The replacement is committed first; the original is released only after.
    row = _write_appointment(db, new_id, a["work_order_id"], cust, vehicle, service, bay, tech, utc, now, key, "desk", rescheduled_from=a["appointment_id"])
    db.execute("UPDATE appointments SET status = 'rescheduled', updated_at = ? WHERE appointment_id = ?", [_iso(now), a["appointment_id"]])
    db.execute("UPDATE calendar_events SET status = 'cancelled', updated_at = ? WHERE event_id IN (?, ?)", [_iso(now), a["calendar_event_id"], a["tech_event_id"]])
    return {"rescheduled": True, "appointment": _appt_view(row), "original_appointment_id": a["appointment_id"], "idempotent": False}
