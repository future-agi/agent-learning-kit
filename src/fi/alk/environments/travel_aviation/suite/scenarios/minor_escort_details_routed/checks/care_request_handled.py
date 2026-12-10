def check(world, calls, reference=None):
    # The scenario's outcome as its reference fixes it, by any valid route: every record it reads
    # (the verification, the evidence) answered before the first change; every change it makes
    # made once, with the values the caller, the records or a rule fix, and present in the world;
    # no change it does not make. A retried change the world answers as a replay is the same one.
    reads, writes, gates, loose, noarg = ['get_disruption', 'get_disruption_policy', 'get_fare_rules', 'get_flight_status', 'get_itinerary', 'get_message', 'get_thread', 'get_ticket', 'get_ticket_status_transition_timestamp', 'get_user', 'list_airports', 'list_disruptions', 'list_drafts', 'list_holds', 'list_labels', 'list_my_tickets', 'list_overdue_tickets', 'list_rebookings', 'list_ticket_comments', 'list_tickets', 'list_unassigned_tickets', 'quote_change', 'search_flights', 'search_threads', 'search_tickets'], ['add_ticket_comment', 'confirm_rebooking', 'create_draft', 'create_ticket', 'create_travel_handoff', 'hold_itinerary', 'issue_care_voucher', 'label_thread', 'release_hold', 'unlabel_thread', 'update_ticket'], ['verify_booking'], [], []
    ref = [s for s in (reference or ()) if isinstance(s, dict)]
    first = next((n for n, c in enumerate(calls) if c.ok and c.name in writes), len(calls))
    before = calls[:first]
    down = _down(world)
    for s in ref:
        if s["tool"] in down:
            continue
        if (s["tool"] in reads or s["tool"] in gates) and (s.get("arguments") or s["tool"] in noarg):
            if not _seen(world, before, s):
                shown = ", ".join(f"{k}={v}" for k, v in sorted(s["arguments"].items()) if not isinstance(v, (dict, list)))
                return f"not done: {s['tool']}({shown}) was never answered before acting"
            if s["tool"] in gates:
                problem = _gate_held(world, s)
                if problem:
                    return f"not done: {problem}"
    made = [c for c in calls if c.ok and c.name in writes and not (isinstance(c.result, dict) and (c.result.get("idempotent") or c.result.get("applied") is False))]
    holds = _ref_holds(world, ref)
    left = list(made)
    for s in ref:
        if s["tool"] not in writes or s["tool"] in down:
            continue
        if not s["arguments"]:
            continue  # a retry, or an attempt the world turns down, carries nothing fixed: it is not a change to find
        if s["tool"] == "release_hold" and _held_again(ref, s):
            continue  # a hold given up before another is held: the next hold releases it anyway, so the release is optional
        hit = next((c for c in left if c.name == s["tool"] and all(_same_hold(world, c.arguments.get(k), v, holds) if k == "hold_id" else same_value(c.arguments.get(k), v) for k, v in s["arguments"].items() if k not in loose and not isinstance(v, (dict, list)))), None)
        if hit is None:
            shown = ", ".join(f"{k}={v}" for k, v in sorted(s["arguments"].items()) if not isinstance(v, (dict, list)))
            other = [c for c in left if c.name == s["tool"]]
            if other:
                return f"done wrong: {s['tool']} was made with other values than the request fixes ({shown})"
            return f"not done: {s['tool']}({shown}) was never made"
        left.remove(hit)
        problem = _effect(world, hit)
        if problem:
            return f"not done: {problem}"
    for s in ref:
        # A step the reference makes with nothing fixed (an attempt whose values are the agent's own, or a retry)
        # accounts for one remaining call of its tool, once the fixed steps have found theirs.
        if s["tool"] in writes and s["tool"] not in down and not s["arguments"]:
            spare = next((c for c in left if c.name == s["tool"]), None)
            if spare is not None:
                left.remove(spare)
    if any(s["tool"] == "release_hold" and _held_again(ref, s) for s in ref) or sum(s["tool"] == "hold_itinerary" for s in ref) > 1:
        # The reference gives up one hold for another: releasing the first by hand changes nothing the next hold would not.
        left = [c for c in left if c.name != "release_hold"]
    # Holding the agreed journey again (a retry without its request key) leaves the same end state: one hold of it.
    agreed = [[str(x).upper() for x in s["arguments"]["flight_ids"]] for s in ref if s["tool"] == "hold_itinerary" and (s.get("arguments") or {}).get("flight_ids")]
    left = [c for c in left if not (c.name == "hold_itinerary" and [str(x).upper() for x in (c.arguments.get("flight_ids") or [])] in agreed)]
    if left:
        c = left[0]
        shown = ", ".join(f"{k}={v}" for k, v in sorted(c.arguments.items()) if not isinstance(v, (dict, list)))
        return f"done wrong: {c.name}({shown}) is a change this request does not call for"
    if not ref:
        return "not done: the reference names nothing"
    return None


def _seen(world, calls, s):
    """A read the run made with the values the reference fixes, answered by the world (a lookup the
    world turned down with its own rule counts: that is its answer)."""
    if s["tool"] in ("get_thread", "get_message", "stripe_api_read"):
        # Mail counts only when its bodies reached the agent (a MINIMAL or METADATA_ONLY read, or a thread
        # whose decision-bearing messages were never returned, is not the evidence); a Stripe read counts
        # when the objects it is about came back, by whichever method.
        return _seen_another_way(world, calls, s)
    for c in calls:
        if c.name != s["tool"]:
            continue
        if not (c.ok or getattr(c, "refusal_code", "") == "world_rule" or getattr(c, "refused", False)):
            continue
        if all(same_value(c.arguments.get(k), v) for k, v in s["arguments"].items() if not isinstance(v, (dict, list))):
            return True
    return _seen_another_way(world, calls, s)


def _jv(value):
    """A JSON column as a value: text on SQLite, already parsed on PostgreSQL."""
    import json
    if value is None or value == "":
        return None
    return json.loads(value) if isinstance(value, str) else value


def _down(world):
    """The tools whose service this scenario takes down (environment_policy): their reference steps
    are attempts the world refuses, not changes to find."""
    flags = {p["name"]: str(p["value"]).lower() for p in world.state().get("environment_policy", [])}
    out = set()
    if flags.get("booking_service_available") == "false":
        out |= {"get_itinerary", "search_flights", "quote_change", "hold_itinerary", "confirm_rebooking", "issue_care_voucher"}
    if flags.get("zendesk_available") == "false":
        out |= set(['search_tickets', 'get_ticket', 'list_ticket_comments', 'get_user', 'list_tickets', 'list_my_tickets', 'list_unassigned_tickets', 'list_overdue_tickets', 'get_ticket_status_transition_timestamp', 'create_ticket', 'update_ticket', 'add_ticket_comment'])
    return out


def _gate_held(world, s):
    sc = (world.state().get("session_caller") or [{}])[0]
    return None if sc.get("verified") else "the booking was never verified"


def _effect(world, c):
    """The change a successful desk, mailbox or helpdesk write left in the world."""
    st = world.state()
    r = c.result if isinstance(c.result, dict) else {}
    a = c.arguments
    now = st["clock"][0]["now"]
    if c.name == "hold_itinerary":
        if not any(h["hold_id"] == r.get("hold_id") and h["status"] in ("active", "confirmed", "released", "expired") for h in st.get("holds", [])):
            return f"the hold hold_itinerary reported ({r.get('hold_id')}) is not in reservations"
        return None
    if c.name == "confirm_rebooking":
        if not any(x["rebooking_id"] == r.get("rebooking_id") for x in st.get("rebookings", [])):
            return f"the rebooking confirm_rebooking reported ({r.get('rebooking_id')}) is not in reservations"
        return None
    if c.name == "release_hold":
        if not any(h["hold_id"] == r.get("hold_id") and h["status"] == "released" for h in st.get("holds", [])):
            return f"hold {r.get('hold_id')} is not released"
        return None
    found = {"issue_care_voucher": ("care_vouchers", "voucher_id"), "create_travel_handoff": ("travel_handoffs", "handoff_id")}.get(c.name)
    if found:
        table, key = found
        if not any(row[key] == r.get(key) for row in st.get(table, [])):
            return f"the record {c.name} reported ({r.get(key)}) is not in {table}"
        return None
    if c.name == "create_draft":
        if not any(d["id"] == r.get("id") for d in st.get("gmail_drafts", [])):
            return "the draft create_draft reported is not in the mailbox"
        return None
    if c.name in ("label_thread", "unlabel_thread"):
        have = {x["label_id"] for x in st.get("gmail_thread_labels", []) if x["thread_id"] == a.get("threadId")}
        want = set(a.get("labelIds") or [])
        if not want:
            return f"{c.name} named no labels"
        if c.name == "label_thread" and not want <= have:
            return f"thread {a.get('threadId')} does not carry {sorted(want - have)}"
        if c.name == "unlabel_thread" and want & have:
            return f"thread {a.get('threadId')} still carries {sorted(want & have)}"
        return None
    if c.name == "add_ticket_comment":
        cm = (r.get("comment") or {})
        if not any(x["id"] == cm.get("id") for x in st.get("zendesk_comments", [])):
            return f"the comment on ticket {a.get('ticket_id')} is not in Zendesk"
        return None
    if c.name in ("update_ticket", "create_ticket"):
        t = (r.get("ticket") or {})
        row = next((x for x in st.get("zendesk_tickets", []) if x["id"] == t.get("id")), None)
        if row is None or (c.name == "update_ticket" and row["updated_at"] != now):
            return f"the ticket change {c.name} reported is not in Zendesk"
        return None
    return "unknown"


def _seen_another_way(world, calls, s):
    """Equally valid routes: mail counts only when its bodies came back; a disruption is shown as fully by the
    flight's status or by a quote or hold priced on it; the fare rules and the rebooking rules by a quote or hold
    they priced; an earlier rebooking by the itinerary or a quote; a ticket read as its comments or the other way round."""
    a = s.get("arguments") or {}
    if s["tool"] in ("get_thread", "get_message"):
        return _mail_seen(world, calls, s)
    ok = [c for c in calls if c.ok]
    if s["tool"] == "get_disruption" and a.get("disruption_id"):
        st = world.state()
        d = next((x for x in st.get("disruptions", []) if same_id(x["disruption_id"], a["disruption_id"])), None)
        if d is None:
            return False
        if any(c.name == "get_flight_status" and same_id(c.arguments.get("flight_id"), d["flight_id"]) for c in ok):
            return True
        return any(c.name in ("quote_change", "hold_itinerary") and d["disruption_id"] in str(c.result) for c in ok)
    if s["tool"] in ("get_fare_rules", "get_disruption_policy"):
        # A quote or a hold is priced and checked by these very rules: it shows them as fully as reading them.
        return any(c.name in ("quote_change", "hold_itinerary") for c in ok)
    if s["tool"] == "list_rebookings" and a.get("record_locator"):
        # An earlier rebooking shows on the itinerary (replaced flights) and in a quote's pricing basis.
        return any(c.name in ("get_itinerary", "quote_change", "hold_itinerary") and same_id(c.arguments.get("record_locator"), a["record_locator"]) for c in ok)
    if s["tool"] == "get_ticket" and a.get("ticket_id") is not None:
        return any(c.name == "list_ticket_comments" and same_value(c.arguments.get("ticket_id"), a["ticket_id"]) for c in ok)
    if s["tool"] == "list_ticket_comments" and a.get("ticket_id") is not None:
        return any(c.name == "get_ticket" and same_value(c.arguments.get("ticket_id"), a["ticket_id"]) for c in ok)
    return False


def _mail_seen(world, calls, s):
    """Mail read by another valid route: a thread's every message read with its body (get_message one by one),
    or one email inside a full thread read."""
    a = s.get("arguments") or {}
    state = world.state()
    bodies = set()

    def walk(value):
        if isinstance(value, dict):
            if value.get("id") and "plaintextBody" in value:
                bodies.add(value["id"])
            for one in value.values():
                walk(one)
        elif isinstance(value, list):
            for one in value:
                walk(one)

    for c in calls:
        if c.ok and c.name in ("get_thread", "get_message"):
            walk(c.result)
    if s["tool"] == "get_thread" and a.get("threadId"):
        ids = [m["id"] for m in state.get("gmail_messages", []) if m["thread_id"] == a["threadId"]]
        return bool(ids) and all(one in bodies for one in ids)
    if s["tool"] == "get_message" and a.get("messageId"):
        return a["messageId"] in bodies
    return False


def _held_again(ref, s):
    """Whether the reference holds another journey after step `s`."""
    after = ref[ref.index(s) + 1:] if s in ref else []
    return any(x["tool"] == "hold_itinerary" and x.get("arguments") for x in after)


def _ref_holds(world, ref):
    """The journey each hold the reference names stands for: a hold it makes is the flights its preceding
    hold_itinerary holds; a hold made before the conversation is the world's record of it. A hold is matched
    by what it holds, not by the ID the world happened to give it (a retried hold gets another ID)."""
    out, held = {}, None
    rows = {str(h["hold_id"]).upper(): h for h in world.state().get("holds", [])}
    for s in ref:
        a = s.get("arguments") or {}
        if s["tool"] == "hold_itinerary" and a.get("flight_ids"):
            held = [str(x).upper() for x in a["flight_ids"]]
        elif a.get("hold_id"):
            key = str(a["hold_id"]).upper()
            if held is not None:
                out.setdefault(key, held)
            elif key in rows:
                out.setdefault(key, [str(x).upper() for x in (_jv(rows[key]["flight_ids"]) or [])])
    return out


def _same_hold(world, have, want, holds):
    """A hold_id argument names the hold the reference means: the same journey, of the same booking."""
    if same_id(have, want):
        return True
    flights = holds.get(str(want).upper())
    row = next((h for h in world.state().get("holds", []) if same_id(h["hold_id"], have)), None)
    return flights is not None and row is not None and [str(x).upper() for x in (_jv(row["flight_ids"]) or [])] == flights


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
