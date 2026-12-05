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
    w = _wo(db, args.get("work_order_id"))
    eid = args.get("estimate_id")
    version = _int(args.get("version"), "version")
    lines_in = args.get("line_numbers")
    if not isinstance(lines_in, list) or not lines_in:
        raise ToolError("line_numbers must list the estimate lines approved.", category="invalid_input")
    nums = sorted({_int(n, "line_numbers") for n in lines_in})
    amount = _int(args.get("amount_cents"), "amount_cents")
    currency = args.get("currency") or ""
    basis = args.get("basis")
    if basis not in ("explicit_consent", "preauthorized_limit"):
        raise ToolError("basis must be explicit_consent or preauthorized_limit.", category="invalid_input")
    old = db.one("SELECT * FROM repair_approvals WHERE request_key = ?", [key])
    if old:
        same = (old["work_order_id"], old["estimate_id"], old["version"], old["line_numbers"], old["amount_cents"], old["currency"], old["basis"]) == (w["work_order_id"], eid, version, ",".join(map(str, nums)), amount, currency, basis)
        if not same:
            raise ToolError(f"request_key {key!r} was already used for a different approval.", category="conflict")
        return {"recorded": True, "approval_id": old["approval_id"], "status": old["status"], "idempotent": True}
    e = db.one("SELECT * FROM estimates WHERE estimate_id = ? AND version = ?", [eid, version])
    if e is None or e["work_order_id"] != w["work_order_id"]:
        raise ToolError(f"Estimate {eid} version {version} is not on {w['work_order_id']}.", category="not_found")
    if e["status"] != "current":
        cur = _current(db, eid)
        raise ToolError(f"Estimate {eid} version {version} is superseded by version {cur['version']} ({_money(cur['total_cents'], cur['currency'])}); an approval of an earlier version does not carry over. Ask the customer about the current version.", category="conflict")
    if currency != e["currency"]:
        raise ToolError(f"The estimate is in {e['currency']}, not {currency!r}.", category="invalid_input")
    lines = {l["line_no"]: l for l in _lines(db, eid, version)}
    for n in nums:
        if n not in lines:
            raise ToolError(f"Estimate {eid} version {version} has no line {n}.", category="not_found")
        if lines[n]["decision"] != "pending":
            raise ToolError(f"Line {n} is already {lines[n]['decision']}.", category="conflict")
    total = sum(lines[n]["amount_cents"] for n in nums)
    if amount != total:
        raise ToolError(f"Lines {nums} come to {_money(total, e['currency'])}, not {_money(amount, e['currency'])}; an approval is for the exact amount.", category="invalid_input")
    caller, _ = _caller(db)
    if basis == "explicit_consent":
        if caller != w["customer_id"]:
            raise ToolError("Explicit consent is recorded only from the vehicle's owner in this conversation; an email or a note is evidence, not consent. Send an approval request instead (request_repair_approval).", category="policy_blocked")
        if args.get("customer_confirmed") is not True:
            raise ToolError("Read the exact lines and amount back and record the approval only after the customer says yes.", category="policy_blocked")
    else:
        limit = w["authorization_limit_cents"]
        if limit is None:
            raise ToolError("No pre-authorized limit is on file for this work order; the customer must approve explicitly.", category="policy_blocked")
        if w["authorized_cents"] + amount > limit:
            raise ToolError(f"{_money(amount, e['currency'])} on top of {_money(w['authorized_cents'], e['currency'])} already authorized exceeds the customer's limit of {_money(limit, e['currency'])}; ask for explicit approval (request_repair_approval).", category="policy_blocked")
    _unavailable(db, "record_repair_approval")
    now = _now(db)
    aid = _next_id(db, "repair_approvals", "approval_id", "AP", 600)
    db.execute("INSERT INTO repair_approvals (approval_id, work_order_id, estimate_id, version, line_numbers, amount_cents, currency, basis, status, recorded_by, request_key, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)",
               [aid, w["work_order_id"], eid, version, ",".join(map(str, nums)), amount, currency, basis, caller or _caller(db)[1], key, _iso(now)])
    for n in nums:
        db.execute("UPDATE estimate_lines SET decision = 'approved' WHERE estimate_id = ? AND version = ? AND line_no = ?", [eid, version, n])
    db.execute("UPDATE approval_requests SET status = 'answered' WHERE work_order_id = ? AND status = 'open'", [w["work_order_id"]])
    waiting = any(lines[n]["part_id"] and (db.one("SELECT on_hand FROM parts WHERE part_id = ?", [lines[n]["part_id"]]) or {"on_hand": 0})["on_hand"] < 1 for n in nums)
    status = "waiting_parts" if waiting else "approved"
    db.execute("UPDATE work_orders SET authorized_cents = authorized_cents + ?, status = ?, updated_at = ? WHERE work_order_id = ?", [amount, status, _iso(now), w["work_order_id"]])
    return {"recorded": True, "approval_id": aid, "estimate_id": eid, "version": version, "line_numbers": nums, "amount_cents": amount,
            "currency": currency, "amount": _money(amount, currency), "basis": basis, "work_order_status": status, "idempotent": False}
