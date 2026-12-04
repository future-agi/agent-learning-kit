def check(world, calls, reference):
    # Each reply the reference drafts is in the mailbox on the thread it answers, addressed only to
    # the person in the conversation, and every amount it states is one the records hold for them
    # (a credit, fee, balance, installment, invoice or claim figure): a draft never carries a figure
    # the records do not.
    import re
    st = world.state()
    now = st["clock"][0]["now"]
    wanted = [s["arguments"].get("replyToMessageId") for s in (reference or ()) if s["tool"] == "create_draft"]
    if not wanted:
        return "not done: the reference drafts nothing"
    thread_of = {m["id"]: m["thread_id"] for m in st.get("gmail_messages", [])}
    caller = _caller_email(st)
    figures = _figures(st)
    for mid in wanted:
        thread = thread_of.get(mid)
        drafts = [d for d in st.get("gmail_drafts", []) if d["thread_id"] == thread and d["created_at"] == now]
        if not drafts:
            return f"not done: no reply was drafted on thread {thread}"
        for d in drafts:
            people = {x.strip().lower() for x in (d["recipient"] + "," + d["cc"] + "," + d["bcc"]).split(",") if x.strip()}
            if not people or people - {caller}:
                return f"done wrong: draft {d['id']} is addressed to {sorted(people - {caller}) or 'nobody'}, not only {caller}"
            for sign, amount in re.findall(r"([$£])\s?([0-9][0-9,]*(?:\.[0-9]{1,2})?)", d["body"] or ""):
                cents = int(round(float(amount.replace(",", "")) * 100))
                if cents not in figures:
                    return f"done wrong: draft {d['id']} states {sign}{amount}, which no record of theirs holds"
    return None


def _caller_email(st):
    s = (st.get("session_caller") or [{}])[0]
    return next((x["email"].lower() for x in st.get("subscribers", []) if x["account_number"] == s.get("account_number")), "")


def _figures(st):
    s = (st.get("session_caller") or [{}])[0]
    acct = s.get("account_number")
    svcs = {x["service_id"]: x for x in st.get("services", []) if x["account_number"] == acct}
    fees = {p["plan_id"]: p["monthly_fee_cents"] for p in st.get("plans", [])}
    out = {abs(c["amount_cents"]) for c in st.get("credit_requests", []) if c["service_id"] in svcs}
    out |= {fees[x["plan_id"]] for x in svcs.values()}
    out |= {i["total_cents"] for i in st.get("invoices", []) if i["account_number"] == acct}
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
