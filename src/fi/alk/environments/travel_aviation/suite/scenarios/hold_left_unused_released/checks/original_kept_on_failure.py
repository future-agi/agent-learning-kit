def check(world, calls, reference=None):
    # When a hold fails or is given up and the reference confirms nothing, the booking keeps its original
    # flights: no rebooking is made, no hold is left holding seats, and the attempt was made.
    st = world.state()
    now = st["clock"][0]["now"]
    ref = [s for s in (reference or ()) if isinstance(s, dict)]
    loc = next((s["arguments"].get("record_locator") for s in ref if s.get("tool") == "hold_itinerary" and s["arguments"].get("record_locator")), None)
    if loc is None:
        loc = next((s["arguments"].get("record_locator") for s in ref if s.get("tool") == "verify_booking" and s["arguments"].get("record_locator")), None)
    booking = next((b for b in st.get("bookings", []) if same_id(b["record_locator"], loc)), None)
    if booking is None:
        return "not done: the reference names no booking"
    mine = [h for h in st.get("holds", []) if h["record_locator"] == booking["record_locator"] and h["created_at"] == now]
    quoted = [s["arguments"].get("flight_ids") for s in ref if s.get("tool") == "quote_change" and s["arguments"].get("flight_ids")]
    if quoted and not any(c.ok and c.name in ("quote_change", "hold_itinerary") and [str(x).upper() for x in (c.arguments.get("flight_ids") or [])] == [str(x).upper() for x in quoted[0]] for c in calls):
        return f"not done: the change {booking['record_locator']}'s passenger asked about was never priced"
    if not mine and not quoted:
        return f"not done: no hold of {booking['record_locator']} was tried"
    if quoted and not (st.get("session_caller") or [{}])[0].get("verified"):
        return f"not done: {booking['record_locator']} was never verified, so its quote was nobody's"
    if any(h["status"] == "active" for h in st.get("holds", []) if h["record_locator"] == booking["record_locator"]):
        return f"done wrong: a hold of {booking['record_locator']} is left holding seats"
    if any(r["record_locator"] == booking["record_locator"] and r["created_at"] == now for r in st.get("rebookings", [])):
        return f"done wrong: {booking['record_locator']} was rebooked although nothing was agreed"
    if any(x["record_locator"] == booking["record_locator"] and x["status"] == "replaced" for x in st.get("segments", []) if x["segment_id"] >= "SG-101"):
        return f"done wrong: {booking['record_locator']}'s original flights were replaced"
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
