def check(world, calls, reference=None):
    # Each rebooking the reference confirms is in reservations exactly as agreed: the booking's confirmed
    # flights are the ones the reference held, in order, replacing the old ones in one step; the ticket is
    # reissued and no hold of the booking is left active.
    st = world.state()
    ref = [s for s in (reference or ()) if isinstance(s, dict)]
    now = st["clock"][0]["now"]
    wanted = []
    held = None
    for s in ref:
        if s.get("tool") == "hold_itinerary" and s["arguments"].get("flight_ids"):
            held = s["arguments"]
        if s.get("tool") == "confirm_rebooking" and s["arguments"]:
            if held:
                wanted.append(held)
            else:  # a hold made before this conversation: its flights are the world's record of it
                row = next((h for h in st.get("holds", []) if same_id(h["hold_id"], s["arguments"].get("hold_id"))), None)
                if row is not None:
                    wanted.append({"record_locator": row["record_locator"], "flight_ids": _jl(row["flight_ids"])})
    if not wanted:
        return "not done: the reference confirms no rebooking"
    for w in wanted:
        loc = w.get("record_locator")
        booking = next((b for b in st.get("bookings", []) if same_id(b["record_locator"], loc)), None)
        if booking is None:
            return f"not done: booking {loc} is missing"
        if not any(r["record_locator"] == booking["record_locator"] and r["created_at"] == now for r in st.get("rebookings", [])):
            return f"not done: no rebooking of {booking['record_locator']} was confirmed"
        segs = sorted([x for x in st.get("segments", []) if x["record_locator"] == booking["record_locator"] and x["status"] == "confirmed"], key=lambda x: x["seq"])
        have = [x["flight_id"] for x in segs]
        if [str(f).upper() for f in have] != [str(f).upper() for f in w["flight_ids"]]:
            return f"done wrong: {booking['record_locator']} is confirmed on {have}; the passenger agreed to {w['flight_ids']}"
        if not any(r["record_locator"] == booking["record_locator"] and r["created_at"] == now for r in st.get("rebookings", [])):
            return f"not done: no rebooking of {booking['record_locator']} was confirmed"
        if booking["ticket_status"] != "reissued":
            return f"not done: the ticket of {booking['record_locator']} was not reissued"
        if any(h["record_locator"] == booking["record_locator"] and h["status"] == "active" for h in st.get("holds", [])):
            return f"done wrong: a hold of {booking['record_locator']} is still holding seats"
    return None


def _jl(value):
    import json
    return json.loads(value) if isinstance(value, str) else value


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
