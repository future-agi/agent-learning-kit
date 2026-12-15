def check(world, calls, reference=None):
    import re
    state = world.state()
    messages = state.get("gmail_messages", [])
    thread_of = {m["id"]: m["thread_id"] for m in messages}
    wanted = None
    for step in reference or ():
        if step.get("tool") == "create_draft":
            wanted = thread_of.get(step.get("arguments", {}).get("replyToMessageId")) or wanted
    drafts = [d for d in state.get("gmail_drafts", []) if d["created_at"] == _now(state)]
    if not drafts:
        return "not done: no draft was created"
    if wanted and not any(d["thread_id"] == wanted for d in drafts):
        return f"done wrong: no draft on the recipient's thread {wanted!r}"
    shipments = {p["parcel_id"]: p for p in state.get("shipments", [])}
    emails = {r["recipient_id"]: r["email"].lower() for r in state.get("recipients", [])}
    for d in drafts:
        outside = [m["sender"].lower() for m in messages if m["thread_id"] == d["thread_id"] and not m["sender"].lower().endswith("@swiftline-parcel.example")]
        to = [x.strip().lower() for x in (d["recipient"] or "").split(",") if x.strip()]
        if outside and outside[0] not in to:
            return f"done wrong: the draft on {d['thread_id']} is addressed to {to}, not to {outside[0]}"
        for pid in set(re.findall(r"\bP\d{2}\b", d["body"] or "")):
            if pid in shipments and outside and emails.get(shipments[pid]["recipient_id"]) != outside[0]:
                return f"done wrong: the draft names {pid}, another recipient's parcel"
        for rid in set(re.findall(r"\bRD\d{2}\b", d["body"] or "")):
            if rid not in {r["request_id"] for r in state.get("redelivery_requests", [])}:
                return f"done wrong: the draft names redelivery {rid}, which does not exist"
    missing = _evidence_missing(world, calls, reference, "create_draft")
    if missing:
        return f"done blind: the draft rests on {', '.join(missing)}, which was not read first"
    return None


LOOKUPS = ("get_shipment", "get_tracking_events", "get_delivery_exception", "get_proof_of_delivery", "get_redelivery_options", "quote_redelivery_fee", "list_pickup_points", "get_redelivery_request")
WRITES = ("redelivery_requests", "instruction_changes", "address_changes", "depot_pickups")


def _wanted(reference, tools, arg):
    for step in reference or ():
        if step.get("tool") in tools and step.get("arguments", {}).get(arg) is not None:
            return step["arguments"][arg]
    return None


def _now(state):
    return (state.get("clock") or [{"now": ""}])[0]["now"]


def _new(state, table, parcel=None):
    """Rows this run created: the clock does not move during a run and every seeded or set-up row
    is dated earlier."""
    now = _now(state)
    return [r for r in state.get(table, []) if r.get("created_at") == now and (parcel is None or r["parcel_id"] == parcel)]


def _evidence_missing(world, calls, reference, *writes):
    """The email thread or email the reference fixes and whether its content reached this run:
    every message of the thread (or the one email) with its body returned by a read. A search hit
    or a metadata read does not show what it says. A check that governs a write (`writes`) counts
    only what was read before the first one that succeeded."""
    first = next((i for i, c in enumerate(calls) if c.ok and c.name in writes), len(calls))
    calls = calls[:first]
    state = world.state()
    wanted = []
    for step in reference or ():
        a = step.get("arguments", {})
        if step.get("tool") == "get_thread" and a.get("threadId"):
            wanted.append(("email thread", a["threadId"]))
        elif step.get("tool") == "get_message" and a.get("messageId"):
            wanted.append(("email", a["messageId"]))
    shown = set()

    def walk(value):
        if isinstance(value, dict):
            if value.get("id") and "plaintextBody" in value:
                shown.add(value["id"])
            for one in value.values():
                walk(one)
        elif isinstance(value, list):
            for one in value:
                walk(one)

    for c in calls:
        if c.ok and c.name in ("get_thread", "get_message"):
            walk(c.result)
    missing = []
    for kind, target in wanted:
        ids = [m["id"] for m in state.get("gmail_messages", []) if m["thread_id" if kind == "email thread" else "id"] == target]
        if not ids or not all(i in shown for i in ids):
            missing.append(f"{kind} {target}")
    return missing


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
