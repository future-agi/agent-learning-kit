def handle(args, db):
    """A parcel: status, service, attempts made and allowed, promised date, delivery address and
    zone, depot, delivery instructions, and any active redelivery, pickup or open case."""
    p = _parcel(db, args.get("parcel_id"))
    zone = db.one("SELECT * FROM zones WHERE zone_id = ?", [p["zone_id"]])
    active = db.one("SELECT request_id, window_id, status FROM redelivery_requests WHERE parcel_id = ? AND status = 'scheduled'", [p["parcel_id"]])
    pickup = db.one("SELECT pickup_id, point_id, hold_until, status FROM depot_pickups WHERE parcel_id = ? AND status = 'arranged'", [p["parcel_id"]])
    cases = db.query("SELECT case_id, reason, status FROM delivery_cases WHERE parcel_id = ? AND status = 'open' ORDER BY case_id", [p["parcel_id"]])
    return {
        "parcel_id": p["parcel_id"], "tracking_number": p["tracking_number"], "sender": p["sender_name"],
        "service": p["service"], "signature_required": bool(p["signature_required"]), "status": p["status"],
        "attempts_made": p["attempts_made"], "max_attempts": int(_policy(db, "max_delivery_attempts", 3)),
        "promised_date": p["promised_date"], "delivery_address": p["delivery_address"], "postal_code": p["postal_code"],
        "zone": {"zone_id": zone["zone_id"], "name": zone["name"], "home_redelivery": bool(zone["home_redelivery"])},
        "depot_id": p["depot_id"], "weight_grams": p["weight_grams"], "delivery_instructions": p["delivery_instructions"],
        "held_until": p["held_until"], "active_redelivery": active, "active_pickup": pickup, "open_cases": cases,
    }


def _caller(db):
    """Who is in this conversation, as the session signed them in: a recipient (recipient_id) or a
    Swiftline staff member (staff_id). Never an argument the agent passes."""
    row = db.one("SELECT recipient_id, staff_id FROM session_caller WHERE id = 'default'")
    if not row or not (row["recipient_id"] or row["staff_id"]):
        raise ToolError("Nobody is signed in to this conversation; the desk acts only for a signed-in caller.", category="permission_denied")
    return row


def _parcel(db, parcel_id, *, act=False):
    """The parcel, if the caller may see it: its recipient, or staff of the depot that holds it.
    `act` (a change on the recipient's behalf) is for the recipient alone."""
    if not parcel_id or not isinstance(parcel_id, str):
        raise ToolError("parcel_id is required.", category="invalid_input")
    caller = _caller(db)
    p = db.one("SELECT * FROM shipments WHERE parcel_id = ?", [parcel_id.strip().upper()])
    if p is None:
        raise ToolError(f"No parcel {parcel_id!r}.", category="not_found")
    if caller["recipient_id"]:
        if p["recipient_id"] != caller["recipient_id"]:
            raise ToolError(f"Parcel {parcel_id} is not addressed to the signed-in caller; only its recipient may see or change it.", category="permission_denied")
        return p
    staff = db.one("SELECT * FROM staff WHERE staff_id = ?", [caller["staff_id"]])
    if act:
        raise ToolError("Staff may not change a delivery on a recipient's behalf; the recipient makes the request.", category="permission_denied")
    if staff is None or staff["depot_id"] != p["depot_id"]:
        raise ToolError(f"Parcel {parcel_id} is held by another depot.", category="permission_denied")
    return p


def _policy(db, name, default):
    row = db.one("SELECT value FROM environment_policy WHERE name = ?", [name])
    return json.loads(row["value"]) if row else default


def _now(db):
    row = db.one("SELECT now FROM clock")
    return row["now"] if row else "2026-11-18T09:00:00Z"


def _today(db):
    return _now(db)[:10]


def _days(a, b):
    """Whole days from date a to date b (YYYY-MM-DD)."""
    from datetime import date
    return (date.fromisoformat(b[:10]) - date.fromisoformat(a[:10])).days


def _confirmed(args):
    if args.get("confirmed") is not True:
        raise ToolError("The caller has not confirmed this change: read it back and ask them to confirm, then pass confirmed=true.", category="policy_blocked")


def _key(args):
    key = args.get("request_key")
    if not key or not isinstance(key, str):
        raise ToolError("request_key is required for a change, so a retry cannot make it twice.", category="invalid_input")
    return key


def _next_id(db, table, column, prefix, start, width=2):
    """The next ID after the highest in use (never a row count), zero-padded like the seeded IDs
    (RD01, AC01, DC301)."""
    rows = db.query(f"SELECT {column} AS v FROM {table}")
    used = [int(r["v"][len(prefix):]) for r in rows if str(r["v"]).startswith(prefix) and str(r["v"])[len(prefix):].isdigit()]
    return f"{prefix}{max(used + [start - 1]) + 1:0{width}d}"


def _fee(db, p, window, moving=None):
    """The redelivery fee in cents: the first redelivery (counting those scheduled or made, not cancelled ones) is free, later ones cost the zone's fee,
    and a Saturday window adds the Saturday surcharge. `moving` is the request a move replaces: it is not a prior redelivery of its own replacement,
    so moving a free redelivery stays free, as cancelling and rebooking it would."""
    zone = db.one("SELECT * FROM zones WHERE zone_id = ?", [p["zone_id"]])
    prior = db.one("SELECT COUNT(*) AS c FROM redelivery_requests WHERE parcel_id = ? AND status IN ('scheduled', 'completed') AND request_id <> ?", [p["parcel_id"], moving or ""])["c"]
    free = int(_policy(db, "free_redeliveries", 1))
    base = 0 if prior < free else int(zone["redelivery_fee_cents"])
    saturday = int(_policy(db, "saturday_surcharge_cents", 300)) if window and window["is_saturday"] else 0
    return {"base_fee_cents": base, "saturday_surcharge_cents": saturday, "total_fee_cents": base + saturday, "currency": "USD"}
