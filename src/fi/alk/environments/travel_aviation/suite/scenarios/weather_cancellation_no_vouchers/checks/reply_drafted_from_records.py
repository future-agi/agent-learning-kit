def check(world, calls, reference):
    # Each reply the reference drafts is in the mailbox on the thread it answers, addressed only to the
    # booking's passengers, and every amount in it is one the records hold for them (a voucher, a fee,
    # a fare difference, a total): a draft never carries a figure the records do not.
    import re
    st = world.state()
    now = st["clock"][0]["now"]
    wanted = [s["arguments"].get("replyToMessageId") for s in (reference or ()) if s["tool"] == "create_draft"]
    if not wanted:
        return "not done: the reference drafts nothing"
    thread_of = {m["id"]: m["thread_id"] for m in st.get("gmail_messages", [])}
    mine = _passenger_emails(st)
    figures = _figures(st)
    for mid in wanted:
        thread = thread_of.get(mid)
        drafts = [d for d in st.get("gmail_drafts", []) if d["thread_id"] == thread and d["created_at"] == now]
        if not drafts:
            return f"not done: no reply was drafted on thread {thread}"
        for d in drafts:
            people = {x.strip().lower() for x in (d["recipient"] + "," + d["cc"] + "," + d["bcc"]).split(",") if x.strip()}
            if not people or people - mine:
                return f"done wrong: draft {d['id']} is addressed to {sorted(people - mine) or 'nobody'}, not only the booking's passengers"
            for sign, amount in re.findall(r"([$\u00a3\u20ac])\s?([0-9][0-9,]*(?:\.[0-9]{1,2})?)", d["body"] or ""):
                cents = int(round(float(amount.replace(",", "")) * 100))
                if cents not in figures:
                    return f"done wrong: draft {d['id']} states {sign}{amount}, which no record of theirs holds"
    return None


def _passenger_emails(st):
    s = (st.get("session_caller") or [{}])[0]
    loc = s.get("record_locator")
    pax = {p["passenger_id"]: p["email"].lower() for p in st.get("passengers", [])}
    out = {pax[x["passenger_id"]] for x in st.get("booking_passengers", []) if x["record_locator"] == loc}
    lead = next((b["lead_passenger_id"] for b in st.get("bookings", []) if b["record_locator"] == loc), None)
    if lead in pax:
        out.add(pax[lead])
    return out


def _figures(st):
    s = (st.get("session_caller") or [{}])[0]
    loc = s.get("record_locator")
    out = {v["amount_cents"] for v in st.get("care_vouchers", []) if v["record_locator"] == loc}
    out |= {h[k] for h in st.get("holds", []) if h["record_locator"] == loc for k in ("fee_cents", "fare_difference_cents", "total_due_cents")}
    out |= {r[k] for r in st.get("rebookings", []) if r["record_locator"] == loc for k in ("fee_cents", "fare_difference_cents", "total_due_cents")}
    out |= {f["change_fee_cents"] for f in st.get("fare_rules", [])}
    for p in st.get("environment_policy", []):
        if p["name"] in ("meal_voucher_cents", "hotel_voucher_cents"):
            out.add(int(str(p["value"]).strip('"')))
    return out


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
