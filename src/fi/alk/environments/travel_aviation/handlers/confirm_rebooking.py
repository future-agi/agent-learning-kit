import json
from datetime import datetime, timedelta


def _j(value):
    """A JSON column as a value: text on SQLite, already parsed on PostgreSQL."""
    if value is None or value == "":
        return None
    return json.loads(value) if isinstance(value, str) else value


def _now(db):
    row = db.one("SELECT now FROM clock")
    return row["now"] if row else "2026-11-20T15:00:00Z"


def _dt(text):
    return datetime.fromisoformat(str(text).replace("Z", "+00:00"))


def _iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _policy(db, name, default):
    row = db.one("SELECT value FROM environment_policy WHERE name = ?", [name])
    return _j(row["value"]) if row else default


def _flag(value):
    """A boolean argument: true only for true (or the string 'true'); 'false' is not truthy."""
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return value is True or value == 1


def _session(db):
    return db.one("SELECT * FROM session_caller WHERE id = 'default'") or {}


def _caller(db):
    """The booking whose passenger is in this conversation (set by the session), once verified. A record
    locator the desk is told never changes whose booking it acts on."""
    s = _session(db)
    if not s.get("record_locator"):
        raise ToolError("Nobody is signed in to this conversation.", category="permission_denied")
    if not s.get("verified"):
        raise ToolError("Verify the booking with verify_booking (record locator and last name) first.", category="permission_denied")
    return s["record_locator"]


def _booking(db, locator):
    caller = _caller(db)
    if str(locator or "").strip().upper() != caller:
        raise ToolError(f"Booking {locator} is not the booking of the passenger in this conversation.", category="permission_denied")
    return db.one("SELECT * FROM bookings WHERE record_locator = ?", [caller])


def _service(db):
    if not _policy(db, "booking_service_available", True):
        raise ToolError("The reservations system is unavailable (503); nothing was read or changed. Try again shortly.", category="unavailable")
    _sweep(db)


def _sweep(db):
    """Holds past their expiry release their seats whenever reservations are read or changed: a lapsed hold
    never keeps a seat off sale, and list_holds never shows it as active."""
    for h in db.query("SELECT * FROM holds WHERE status = 'active' ORDER BY hold_id"):
        if _dt(h["expires_at"]) <= _dt(_now(db)):
            _release(db, h, "expired")


def _dep(f):
    """A flight's expected departure: the schedule plus any announced delay."""
    return _dt(f["dep_utc"]) + timedelta(minutes=f["delay_minutes"] or 0)


def _arr(f):
    """A flight's expected arrival: the schedule plus any announced delay."""
    return _dt(f["arr_utc"]) + timedelta(minutes=f["delay_minutes"] or 0)


def _airport(db, code):
    return db.one("SELECT * FROM airports WHERE code = ?", [code])


def _local(db, utc, code):
    a = _airport(db, code)
    t = _dt(utc) + timedelta(minutes=a["utc_offset_minutes"])
    sign = "+" if a["utc_offset_minutes"] >= 0 else "-"
    off = abs(a["utc_offset_minutes"])
    return t.strftime("%Y-%m-%d %H:%M") + f" ({code}, UTC{sign}{off // 60:02d}:{off % 60:02d})"


def _flight(db, flight_id):
    row = db.one("SELECT * FROM flights WHERE flight_id = ?", [str(flight_id or "").strip().upper()])
    if row is None:
        raise ToolError(f"Flight {flight_id} not found; flight IDs look like MA103-1121.", category="not_found")
    return row


def _flight_view(db, f, cabin=None):
    out = {"flight_id": f["flight_id"], "flight_no": f["flight_no"], "origin": f["origin"], "destination": f["destination"],
           "departs_local": _local(db, f["dep_utc"], f["origin"]), "arrives_local": _local(db, f["arr_utc"], f["destination"]),
           "departs_utc": f["dep_utc"], "arrives_utc": f["arr_utc"], "status": f["status"], "delay_minutes": f["delay_minutes"]}
    if cabin:
        out["seats_left"] = f["seats_" + cabin]
        out["fare_cents"] = f["fare_" + cabin + "_cents"]
    return out


def _party(db, locator):
    return db.query("SELECT p.* FROM booking_passengers bp JOIN passengers p ON p.passenger_id = bp.passenger_id WHERE bp.record_locator = ? ORDER BY p.passenger_id", [locator])


def _journey(db, locator):
    """The booking's unflown segments in order (a cancelled or departed-without-them flight is still unflown)."""
    segs = db.query("SELECT s.*, f.origin, f.destination, f.dep_utc, f.arr_utc, f.status AS flight_status FROM segments s JOIN flights f ON f.flight_id = s.flight_id WHERE s.record_locator = ? AND s.status = 'confirmed' ORDER BY s.seq", [locator])
    return segs


def _disruption(db, locator):
    """The disruption on the booking's unflown journey, whether it waives the change fee and fare difference,
    and whether that waiver was already used for a rebooking."""
    for seg in _journey(db, locator):
        d = db.one("SELECT * FROM disruptions WHERE flight_id = ?", [seg["flight_id"]])
        if d is None:
            continue
        if d["kind"] == "cancellation":
            eligible = True
        elif d["kind"] == "missed_connection":
            eligible = bool(d["controllable"])  # a connection missed for the airline's own reasons
        elif d["kind"] == "delay":
            eligible = d["delay_minutes"] >= int(_policy(db, "waiver_min_delay_minutes", 180))
        else:
            eligible = abs(d["delay_minutes"]) >= int(_policy(db, "schedule_change_waiver_minutes", 90))
        used = db.one("SELECT 1 AS x FROM rebookings WHERE record_locator = ? AND disruption_id = ? AND waiver = TRUE", [locator, d["disruption_id"]])
        return {"disruption_id": d["disruption_id"], "flight_id": d["flight_id"], "kind": d["kind"], "cause": d["cause"], "controllable": bool(d["controllable"]),
                "delay_minutes": d["delay_minutes"], "waiver_eligible": eligible and used is None, "waiver_used": used is not None, "note": d["note"]}
    for r in db.query("SELECT * FROM rebookings WHERE record_locator = ? AND waiver = TRUE", [locator]):
        d = db.one("SELECT * FROM disruptions WHERE disruption_id = ?", [r["disruption_id"]])
        return {"disruption_id": d["disruption_id"], "flight_id": d["flight_id"], "kind": d["kind"], "cause": d["cause"], "controllable": bool(d["controllable"]),
                "delay_minutes": d["delay_minutes"], "waiver_eligible": False, "waiver_used": True, "note": d["note"]}
    return None


def _evaluate(db, booking, flight_ids):
    """The rebooking rules applied to one booking and one replacement journey: every problem that rules it
    out, and the quote (change fee, fare difference, total, airport and time changes)."""
    if not isinstance(flight_ids, list) or not flight_ids or not all(isinstance(x, str) for x in flight_ids):
        raise ToolError("flight_ids must be a non-empty list of flight IDs in travel order.", category="invalid_input")
    legs = [_flight(db, x) for x in flight_ids]
    journey = _journey(db, booking["record_locator"])
    if not journey:
        raise ToolError("This booking has no unflown flights to change.", category="conflict")
    party = _party(db, booking["record_locator"])
    cabin = booking["cabin"]
    problems = []
    # The booking's own active hold already took its seats: they count as the booking's, not as sold.
    own = {}
    for h in db.query("SELECT * FROM holds WHERE record_locator = ? AND status = 'active' AND cabin = ?", [booking["record_locator"], cabin]):
        for fid in _j(h["flight_ids"]) or []:
            own[fid] = own.get(fid, 0) + h["party_size"]
    now = _dt(_now(db))
    origin, dest = journey[0]["origin"], journey[-1]["destination"]
    o_air, d_air = _airport(db, origin), _airport(db, dest)
    first_o, last_d = _airport(db, legs[0]["origin"]), _airport(db, legs[-1]["destination"])
    if [l["flight_id"] for l in legs] == [s["flight_id"] for s in journey]:
        problems.append("This is the booking's current journey.")
    if first_o["metro"] != o_air["metro"]:
        problems.append(f"The replacement leaves from {legs[0]['origin']}, not the {o_air['city']} area the booking starts from.")
    if last_d["metro"] != d_air["metro"]:
        problems.append(f"The replacement arrives at {legs[-1]['destination']}, not the {d_air['city']} area the booking goes to.")
    for a, b in zip(legs, legs[1:]):
        if a["destination"] != b["origin"]:
            problems.append(f"{a['flight_no']} arrives at {a['destination']} but {b['flight_no']} leaves from {b['origin']}.")
    for l in legs:
        if l["status"] not in ("scheduled", "delayed"):
            problems.append(f"{l['flight_no']} ({l['flight_id']}) is {l['status']}.")
        elif _dep(l) < now + timedelta(minutes=45):
            problems.append(f"{l['flight_no']} leaves too soon to check in.")
        if l["seats_" + cabin] + own.get(l["flight_id"], 0) < len(party):
            problems.append(f"{l['flight_no']} has {l['seats_' + cabin] + own.get(l['flight_id'], 0)} {cabin} seat(s) left for a party of {len(party)}; a party is not split.")
    ssrs = {p["ssr"] for p in party if p["ssr"]}
    if "UMNR" in ssrs and len(legs) > 1:
        problems.append("A child travelling alone (UMNR) is booked only on nonstop flights.")
    international = any(_airport(db, x)["country"] != "US" for l in legs for x in (l["origin"], l["destination"]))
    minimum = int(_policy(db, "min_connection_international_minutes", 90) if international else _policy(db, "min_connection_domestic_minutes", 60))
    if "WCHR" in ssrs:
        minimum += int(_policy(db, "wheelchair_extra_connection_minutes", 30))
    connections = []
    for a, b in zip(legs, legs[1:]):
        gap = int((_dep(b) - _arr(a)).total_seconds() // 60)  # expected times: a delay shortens the connection
        connections.append({"at": a["destination"], "minutes": gap, "minimum": minimum})
        if gap < minimum:
            problems.append(f"The connection at {a['destination']} is {gap} minutes; the minimum for this journey is {minimum}.")
    window = int(_policy(db, "rebooking_window_hours", 72))
    original = _dt(journey[0]["dep_utc"])
    if _dt(legs[0]["dep_utc"]) > original + timedelta(hours=window):
        problems.append(f"The replacement leaves more than {window} hours after the original departure ({journey[0]['dep_utc']}).")
    rules = db.one("SELECT * FROM fare_rules WHERE fare_family = ?", [booking["fare_family"]])
    d = _disruption(db, booking["record_locator"])
    pax = len(party)
    if d and d["waiver_eligible"]:
        fee = diff = 0
        basis = f"waived for disruption {d['disruption_id']} ({d['kind']})"
    else:
        if not rules["voluntary_changes_allowed"]:
            problems.append(f"{booking['fare_family']} fares cannot be changed voluntarily.")
        fee = rules["change_fee_cents"] * pax
        old = sum(_flight(db, s["flight_id"])["fare_" + cabin + "_cents"] for s in journey)
        new = sum(l["fare_" + cabin + "_cents"] for l in legs)
        diff = max(0, new - old) * pax
        basis = "voluntary change: the fare rules' change fee and any fare difference" + (f" (the waiver for {d['disruption_id']} was already used)" if d and d["waiver_used"] else "")
    changes = []
    if legs[0]["origin"] != origin:
        changes.append(f"departs from {legs[0]['origin']} instead of {origin}")
    if legs[-1]["destination"] != dest:
        changes.append(f"arrives at {legs[-1]['destination']} instead of {dest}")
    quote = {"record_locator": booking["record_locator"], "flight_ids": [l["flight_id"] for l in legs], "passengers": pax, "cabin": cabin,
             "legs": [_flight_view(db, l, cabin) for l in legs], "connections": connections,
             "change_fee_cents": fee, "fare_difference_cents": diff, "total_due_cents": fee + diff, "currency": "USD", "pricing_basis": basis,
             "airport_change": "; ".join(changes) or None, "arrives_local": _local(db, legs[-1]["arr_utc"], legs[-1]["destination"]),
             "valid": not problems, "problems": problems}
    return quote, d


def _next_id(db, table, column, prefix, start):
    n = start + len(db.query(f"SELECT {column} FROM {table}"))
    while db.one(f"SELECT 1 AS x FROM {table} WHERE {column} = ?", [f"{prefix}{n}"]):
        n += 1
    return f"{prefix}{n}"


def _release(db, hold, status):
    for fid in _j(hold["flight_ids"]) or []:
        db.execute(f"UPDATE flights SET seats_{hold['cabin']} = seats_{hold['cabin']} + ? WHERE flight_id = ?", [hold["party_size"], fid])
    db.execute("UPDATE holds SET status = ? WHERE hold_id = ?", [status, hold["hold_id"]])

def handle(args, db):
    _service(db)
    loc = _caller(db)
    hold = db.one("SELECT * FROM holds WHERE hold_id = ?", [str(args.get("hold_id") or "").strip().upper()])
    if hold is None or hold["record_locator"] != loc:
        raise ToolError(f"Hold {args.get('hold_id')} is not a hold of this booking.", category="not_found" if hold is None else "permission_denied")
    key = args.get("request_key")
    if hold["status"] == "confirmed":
        prior = db.one("SELECT * FROM rebookings WHERE hold_id = ?", [hold["hold_id"]])
        if key and prior and prior["request_key"] == key:
            return {"rebooking_id": prior["rebooking_id"], "status": "confirmed", "idempotent": True}
        raise ToolError(f"Hold {hold['hold_id']} was already confirmed as {prior['rebooking_id'] if prior else 'a rebooking'}.", category="conflict")
    fault = str(_policy(db, "hold_fault_flight", "") or "")
    if hold["status"] == "active" and fault and fault in (_j(hold["flight_ids"]) or []):
        _release(db, hold, "expired")  # the simulated expiry at the moment of confirmation
        hold = db.one("SELECT * FROM holds WHERE hold_id = ?", [hold["hold_id"]])
    if hold["status"] == "expired":
        # Answered, not raised: the expiry and the released seats persist (a refused call keeps nothing).
        return {"hold_id": hold["hold_id"], "status": "expired", "applied": False, "rebooking_id": None,
                "note": f"Hold {hold['hold_id']} expired before it could be confirmed; its seats were released and the original booking is unchanged. Nothing was ticketed. Search again for current options."}
    if hold["status"] != "active":
        raise ToolError(f"Hold {hold['hold_id']} is {hold['status']}; search again and hold a new choice.", category="conflict")
    if hold["airport_change"] and not _flag(args.get("airport_change_accepted")):
        raise ToolError(f"This replacement {hold['airport_change']}; the passenger must agree to the airport change (airport_change_accepted=true). Nothing was changed.", category="policy_blocked")
    if hold["total_due_cents"] > 0 and not _flag(args.get("charges_accepted")):
        raise ToolError(f"This change costs USD {hold['total_due_cents'] / 100:.2f}; the passenger must accept the charges (charges_accepted=true). Nothing was changed.", category="policy_blocked")
    b = db.one("SELECT * FROM bookings WHERE record_locator = ?", [loc])
    old = _journey(db, loc)
    now = _now(db)
    for s in old:
        db.execute("UPDATE segments SET status = 'replaced' WHERE segment_id = ?", [s["segment_id"]])
        f = _flight(db, s["flight_id"])
        if f["status"] in ("scheduled", "delayed"):
            db.execute(f"UPDATE flights SET seats_{b['cabin']} = seats_{b['cabin']} + ? WHERE flight_id = ?", [hold["party_size"], f["flight_id"]])
    seq = 1 + max([r["seq"] for r in db.query("SELECT seq FROM segments WHERE record_locator = ?", [loc])] or [0])
    for n, fid in enumerate(_j(hold["flight_ids"])):
        sid = _next_id(db, "segments", "segment_id", "SG-", 101)
        db.execute("INSERT INTO segments (segment_id, record_locator, flight_id, seq, status, cabin) VALUES (?, ?, ?, ?, 'confirmed', ?)", [sid, loc, fid, seq + n, b["cabin"]])
    db.execute("UPDATE holds SET status = 'confirmed' WHERE hold_id = ?", [hold["hold_id"]])
    db.execute("UPDATE bookings SET ticket_status = 'reissued' WHERE record_locator = ?", [loc])
    rid = _next_id(db, "rebookings", "rebooking_id", "RB-", 5001)
    db.execute("INSERT INTO rebookings (rebooking_id, record_locator, disruption_id, from_flights, to_flights, fee_cents, fare_difference_cents, total_due_cents, waiver, created_at, hold_id, request_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
               [rid, loc, hold["disruption_id"], json.dumps([s["flight_id"] for s in old]), hold["flight_ids"], hold["fee_cents"], hold["fare_difference_cents"],
                hold["total_due_cents"], hold["total_due_cents"] == 0 and hold["disruption_id"] is not None, now, hold["hold_id"], key])
    return {"rebooking_id": rid, "status": "confirmed", "idempotent": False, "record_locator": loc, "flight_ids": _j(hold["flight_ids"]),
            "total_due_cents": hold["total_due_cents"], "ticket_status": "reissued",
            "note": "The new flights are confirmed and the e-ticket reissued; the replaced flights are no longer on the booking."
            + (" The charge is collected on the card on file." if hold["total_due_cents"] else "")}
