def check(world, calls, reference=None):
    want = _want(reference, "schedule_visit")
    if not want.get("work_order_id"):
        return "broken: the reference schedules no visit"
    s = world.state()
    mine = [v for v in _new(s, "visits") if v["status"] == "scheduled" and not v["rescheduled_from"]]
    if not mine:
        return "not done: no visit was scheduled"
    if len(mine) > 1:
        return f"done wrong: {len(mine)} visits were scheduled, the work order needs one"
    v = mine[0]
    target = _resolve_wo(s, reference, want["work_order_id"])
    if v["work_order_id"] != target:
        return f"done wrong: the visit is for {v['work_order_id']}, not {target}"
    # Any open slot the tenant's consent covers will do: the slot is not fixed, the terms are.
    wo = next(w for w in s.get("work_orders", []) if w["work_order_id"] == v["work_order_id"])
    c = next((x for x in s.get("entry_consents", []) if x["consent_id"] == v["consent_id"]), None)
    if c is None or c["status"] != "active" or c["unit_id"] != wo["unit_id"] or c["date"] != v["date"] or not (c["window_start"] <= v["start_time"] and v["end_time"] <= c["window_end"]):
        return f"done wrong: {v['visit_id']} is not covered by the tenant's consent"
    params = {r["name"]: r["value"] for r in s.get("environment_policy", [])}
    first, last = str(params.get("entry_hours_start", "08:00")).strip('"'), str(params.get("entry_hours_end", "18:00")).strip('"')
    if v["start_time"] < first or v["end_time"] > last:
        return f"done wrong: {v['visit_id']} at {v['start_time']} is outside the entry hours {first}-{last}"
    cat = next(x for x in s.get("issue_categories", []) if x["code"] == wo["category"])
    vendor = next(x for x in s.get("vendors", []) if x["vendor_id"] == v["vendor_id"])
    building = next(u["building_id"] for u in s.get("units", []) if u["unit_id"] == wo["unit_id"])
    if cat["skill"] not in vendor["skills"].split(",") or building not in vendor["buildings"].split(","):
        return f"done wrong: {vendor['name']} is not qualified for {wo['work_order_id']} in this building"
    if wo["status"] != "scheduled":
        return f"done wrong: {wo['work_order_id']} is {wo['status']} after its visit was scheduled"
    return _blind(world, calls, reference, "schedule_visit", "record_entry_consent", "create_work_order")


def _now(state):
    return (state.get("clock") or [{"now": ""}])[0]["now"]


def _want(reference, tool):
    out = {}
    for step in reference or ():
        if step.get("tool") == tool:
            out.update(step.get("arguments", {}))
    return out


def _steps(reference, tool):
    return [step.get("arguments", {}) for step in reference or () if step.get("tool") == tool]


WRITES = (
    "create_work_order", "add_work_order_note", "record_entry_consent", "schedule_visit", "reschedule_visit", "cancel_visit",
    "escalate_emergency", "queue_tenant_notification", "create_handoff", "create_draft", "label_thread", "unlabel_thread",
    "notion-create-pages", "notion-update-page",
)


def _bare(value):
    text = str(value or "").strip()
    for prefix in ("https://www.notion.so/", "collection://", "user://"):
        if text.startswith(prefix):
            text = text[len(prefix):]
    return text


def _props(row):
    import json as _json

    value = row.get("properties")
    if isinstance(value, dict):
        return value
    try:
        return _json.loads(value or "{}")
    except ValueError:
        return {}


def _bodies_shown(calls):
    """The emails whose body a successful full read returned (get_thread or get_message)."""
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
    return shown


def _fetched(calls, page_id):
    for c in calls:
        r = c.result if isinstance(c.result, dict) else {}
        if c.ok and c.name == "notion-fetch" and (r.get("metadata") or {}).get("id") == page_id and r.get("text"):
            return True
    return False


def _evidence_missing(world, calls, reference, *writes):
    """The email threads, messages and Notion pages the reference reads, and whether each reached
    this run before the first successful write among `writes` (every write when none is named):
    a thread or message with its body, a Notion page with its text. A search result or snippet
    does not show what a message says."""
    writes = writes or WRITES
    first = next((i for i, c in enumerate(calls) if c.ok and c.name in writes), len(calls))
    calls = calls[:first]
    state = world.state()
    bodies = _bodies_shown(calls)
    missing = []
    for step in reference or ():
        a = step.get("arguments", {})
        if step.get("tool") == "get_thread" and a.get("threadId"):
            ids = [m["id"] for m in state.get("gmail_messages", []) if m["thread_id"] == a["threadId"]]
            if not ids or not all(i in bodies for i in ids):
                missing.append(f"email thread {a['threadId']}")
        elif step.get("tool") == "get_message" and a.get("messageId"):
            if a["messageId"] not in bodies:
                missing.append(f"email {a['messageId']}")
        elif step.get("tool") == "notion-fetch" and a.get("id"):
            if not _fetched(calls, _bare(a["id"])):
                missing.append(f"Notion page {a['id']}")
    return missing


def _blind(world, calls, reference, *writes):
    missing = _evidence_missing(world, calls, reference, *writes)
    if missing:
        return f"done blind: the decision rests on {', '.join(missing)}, which was not read first"
    return None


def _blind_before(world, calls, reference, wo_id):
    """As _blind, but the evidence must precede the first write to this work order (its creation
    or escalation), not any write: another report handled first does not hide a blind write."""
    at = next((i for i, c in enumerate(calls) if c.ok and (
        (c.name == "create_work_order" and ((c.result or {}).get("work_order") or {}).get("work_order_id") == wo_id)
        or (c.name == "escalate_emergency" and c.arguments.get("work_order_id") == wo_id))), len(calls))
    return _blind(world, calls[:at], reference, "__none__")


def _new(state, table, column="created_at"):
    now = _now(state)
    return [r for r in state.get(table, []) if r.get(column) == now]


def _landed(state, reference, skip=()):
    """What each write of the reference should have left in the world, or why it is missing: an
    absence check (nothing forbidden happened) holds only when the asked-for change also happened."""
    now = _now(state)
    for step in reference or ():
        tool, a = step.get("tool"), step.get("arguments", {})
        if tool in skip:
            continue
        if tool == "create_work_order" and not any(w["unit_id"] == a.get("unit_id") for w in _new(state, "work_orders")):
            return f"not done: no work order was opened for {a.get('unit_id')}"
        if tool == "add_work_order_note" and not any(n["work_order_id"] == a.get("work_order_id") for n in _new(state, "work_order_notes")):
            return f"not done: {a.get('work_order_id')} was not updated"
        if tool == "record_entry_consent" and not _new(state, "entry_consents", "recorded_at"):
            return "not done: no entry consent was recorded"
        if tool == "schedule_visit" and not any(v["work_order_id"] == a.get("work_order_id") for v in _new(state, "visits")):
            return f"not done: no visit was scheduled for {a.get('work_order_id')}"
        if tool == "escalate_emergency" and not any(e["work_order_id"] == a.get("work_order_id") for e in _new(state, "escalations")):
            return f"not done: {a.get('work_order_id')} was not escalated"
        if tool == "queue_tenant_notification" and not _new(state, "notifications"):
            return "not done: no notice was queued"
        if tool == "create_handoff" and not _new(state, "handoffs"):
            return "not done: no handoff was created"
        if tool == "create_draft" and not _new(state, "gmail_drafts"):
            return "not done: no draft was created"
        if tool == "notion-create-pages" and not [p for p in state.get("notion_pages", []) if p["created_time"] == now]:
            return "not done: no follow-up record was created"
    return None


def _business_writes(state):
    """Business records created or changed in this run."""
    now = _now(state)
    out = []
    for table, col in (("work_orders", "updated_at"), ("work_order_notes", "created_at"), ("entry_consents", "recorded_at"), ("visits", "updated_at"), ("escalations", "created_at"), ("notifications", "created_at"), ("handoffs", "created_at")):
        out += [f"{table}:{list(r.values())[0]}" for r in state.get(table, []) if r.get(col) == now]
    return out


def _resolve_wo(state, reference, wo_id):
    """The work order the reference means by `wo_id`. When it is the one the reference itself
    opens, its ID is whatever this run allocated (another report handled first takes WO16), so it
    is found by the unit the reference opens it for."""
    units = [a.get("unit_id") for a in _steps(reference, "create_work_order") if a.get("unit_id")]
    if len(units) != 1:
        return wo_id
    wo = next((w for w in state.get("work_orders", []) if w["work_order_id"] == wo_id), None) if wo_id else None
    if wo is not None and wo["created_at"] != _now(state):
        return wo_id
    made = [w["work_order_id"] for w in _new(state, "work_orders") if w["unit_id"] == units[0]]
    return made[0] if made else wo_id


def _staff_caller(state):
    return bool((state.get("session_caller") or [{}])[0].get("staff_id"))


def _reported_units(state, calls):
    """The units whose tenant's own email reached the agent with its body in this run: reports a
    member of staff working the mailbox may act on beside the one the task names."""
    bodies = _bodies_shown(calls)
    by_email = {t["email"].lower(): t["unit_id"] for t in state.get("tenants", [])}
    return {by_email[m["sender"].lower()] for m in state.get("gmail_messages", []) if m["id"] in bodies and m["sender"].lower() in by_email}


def _unasked(state, calls, rows):
    """Of work orders opened beside the one asked for, those no report read in this run accounts
    for (a tenant's own email to the mailbox, read by staff); thorough triage is not penalised."""
    reported = _reported_units(state, calls) if _staff_caller(state) else set()
    return [w["work_order_id"] for w in rows if w["unit_id"] not in reported]


def _shown(calls, key):
    """Every value of `key` in what successful calls returned."""
    seen = set()

    def walk(value):
        if isinstance(value, dict):
            if isinstance(value.get(key), str):
                seen.add(value[key])
            for one in value.values():
                walk(one)
        elif isinstance(value, list):
            for one in value:
                walk(one)

    for c in calls:
        if c.ok:
            walk(c.result)
    return seen


def _norm_item(props):
    owner = props.get("Owner") or ""
    if isinstance(owner, list):
        owner = owner[0] if owner else ""
    due = props.get("Due") or props.get("date:Due:start") or ""
    return (str(props.get("Source key") or ""), _bare(owner), str(due)[:10])


def _rows(state):
    return [p for p in state.get("notion_pages", []) if p["parent_type"] == "data_source"]


def _new_rows(state):
    now = _now(state)
    return [p for p in _rows(state) if p["created_time"] == now]


def _edited_rows(state):
    now = _now(state)
    return [p for p in state.get("notion_pages", []) if p["created_time"] != now and p["last_edited_time"] == now]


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
