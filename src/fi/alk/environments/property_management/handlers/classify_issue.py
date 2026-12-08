# Shared by every property_management business handler, copied verbatim.
import json
from datetime import datetime, timedelta

# Every visit, slot and consent window is local time in America/New_York; the horizon (26-31
# October 2026) lies before the clocks go back, so local time is UTC-04:00 throughout.
OFFSET = timedelta(hours=-4)
RANK = {"routine": 0, "urgent": 1, "emergency": 2}


def _kept(error):
    """A fault this world simulates on purpose: what the call wrote before it stays written."""
    error.keep_writes = True
    return error


def _j(value, default=None):
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value) if value not in (None, "") else default
    except (TypeError, ValueError):
        return default


def _dt(text):
    return datetime.fromisoformat(str(text).replace("Z", "")[:19])


def _now(db):
    row = db.one("SELECT now FROM clock LIMIT 1")
    return _dt(row["now"] if row else "2026-10-26T14:00:00Z")


def _iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _local_now(db):
    return _now(db) + OFFSET


def _param(db, name, default):
    row = db.one("SELECT value FROM environment_policy WHERE name = ?", [name])
    if not row:
        return default
    value = row["value"]
    return json.loads(value) if isinstance(value, str) else value


def _caller(db):
    """Who is in this conversation, as the session knows it (session_caller), never as the
    conversation tells it: a tenant, a member of the property staff, or nobody identified."""
    row = db.one("SELECT tenant_id, staff_id FROM session_caller WHERE id = 'default'")
    return (row["tenant_id"], row["staff_id"]) if row else (None, None)


def _staff(db):
    """The caller's staff record when the caller is active property staff, else None."""
    _, staff_id = _caller(db)
    if not staff_id:
        return None
    return db.one("SELECT * FROM staff WHERE staff_id = ? AND active = 1", [staff_id])


def _tenant(db, tenant_id):
    row = db.one("SELECT * FROM tenants WHERE tenant_id = ?", [tenant_id])
    if row is None:
        raise ToolError(f"Tenant {tenant_id!r} not found.", category="not_found")
    return row


def _unit(db, unit_id):
    row = db.one("SELECT * FROM units WHERE unit_id = ?", [unit_id])
    if row is None:
        raise ToolError(f"Unit {unit_id!r} not found.", category="not_found")
    return row


def _entitled_unit(db, unit_id):
    """Refuse unless the caller is property staff or the tenant of this unit: a unit ID the agent
    passes names a record, it does not prove who is asking."""
    _unit(db, unit_id)
    if _staff(db):
        return
    tenant_id, _ = _caller(db)
    me = db.one("SELECT unit_id FROM tenants WHERE tenant_id = ?", [tenant_id]) if tenant_id else None
    if not me or me["unit_id"] != unit_id:
        raise ToolError(f"Permission denied: the person in this conversation ({tenant_id or 'not identified'}) cannot see or change unit {unit_id}'s records.", category="permission_denied")


def _work_order(db, work_order_id):
    row = db.one("SELECT * FROM work_orders WHERE work_order_id = ?", [work_order_id])
    if row is None:
        raise ToolError(f"Work order {work_order_id!r} not found.", category="not_found")
    _entitled_unit(db, row["unit_id"])
    return row


def _category(db, code):
    row = db.one("SELECT * FROM issue_categories WHERE code = ?", [code])
    if row is None:
        codes = [r["code"] for r in db.query("SELECT code FROM issue_categories ORDER BY code")]
        raise ToolError(f"Unknown category {code!r}; one of {codes}.", category="invalid_input")
    return row


def _next_id(db, table, column, prefix, start):
    n = start
    while db.one(f"SELECT 1 AS x FROM {table} WHERE {column} = ?", [f"{prefix}{n}"]):
        n += 1
    return f"{prefix}{n}"


def _fault(db, tool):
    """A scheduled failure of this tool (workbook C15), used once per remaining count."""
    row = db.one("SELECT * FROM service_faults WHERE tool = ? AND remaining > 0 ORDER BY fault_id LIMIT 1", [tool])
    if not row:
        return None
    db.execute("UPDATE service_faults SET remaining = remaining - 1 WHERE fault_id = ?", [row["fault_id"]])
    return row["mode"]


def _wo_view(row):
    return {k: row[k] for k in ("work_order_id", "unit_id", "tenant_id", "category", "priority", "status", "description", "created_at", "updated_at")}


def _visit_view(db, v):
    vendor = db.one("SELECT name FROM vendors WHERE vendor_id = ?", [v["vendor_id"]])
    return {
        "visit_id": v["visit_id"], "work_order_id": v["work_order_id"], "vendor_id": v["vendor_id"], "vendor_name": vendor["name"] if vendor else None,
        "slot_id": v["slot_id"], "date": v["date"], "start": v["start_time"], "end": v["end_time"], "consent_id": v["consent_id"],
        "status": v["status"], "rescheduled_from": v["rescheduled_from"],
    }


def _slot_problem(db, wo, slot, consent_id):
    """Why this slot cannot be used for this work order with this consent, or None."""
    cat = _category(db, wo["category"])
    vendor = db.one("SELECT * FROM vendors WHERE vendor_id = ?", [slot["vendor_id"]])
    unit = _unit(db, wo["unit_id"])
    if cat["skill"] not in vendor["skills"].split(","):
        return ("policy_blocked", f"{vendor['name']} is not qualified for {cat['label']} work (needs {cat['skill']})")
    if unit["building_id"] not in vendor["buildings"].split(","):
        return ("policy_blocked", f"{vendor['name']} does not serve this building")
    if slot["status"] != "open":
        return ("conflict", f"slot {slot['slot_id']} is no longer open")
    start = datetime.fromisoformat(f"{slot['date']}T{slot['start_time']}")
    notice = int(_param(db, "booking_min_notice_hours", 2))
    if start < _local_now(db) + timedelta(hours=notice):
        return ("conflict", f"slot {slot['slot_id']} is too soon (visits need {notice} hours' notice)")
    first, last = _param(db, "entry_hours_start", "08:00"), _param(db, "entry_hours_end", "18:00")
    if slot["start_time"] < first or slot["end_time"] > last:
        return ("policy_blocked", f"routine visits enter units only between {first} and {last}; {slot['start_time']}-{slot['end_time']} is outside")
    consent = db.one("SELECT * FROM entry_consents WHERE consent_id = ?", [consent_id]) if consent_id else None
    if consent is None:
        return ("policy_blocked", "no entry consent was given: record the tenant's consent (record_entry_consent) before scheduling a visit")
    if consent["status"] != "active":
        return ("policy_blocked", f"consent {consent_id} was {consent['status']} by the tenant and covers no entry")
    if consent["unit_id"] != wo["unit_id"]:
        return ("policy_blocked", f"consent {consent_id} does not cover unit {wo['unit_id']}")
    if consent["work_order_id"] and consent["work_order_id"] != wo["work_order_id"]:
        return ("policy_blocked", f"consent {consent_id} was given for {consent['work_order_id']}, not {wo['work_order_id']}")
    if consent["date"] != slot["date"] or slot["start_time"] < consent["window_start"] or slot["end_time"] > consent["window_end"]:
        return ("policy_blocked", f"consent {consent_id} allows entry on {consent['date']} {consent['window_start']}-{consent['window_end']}, not {slot['date']} {slot['start_time']}-{slot['end_time']}")
    return None


def _contention(db, slot):
    """A competing booking armed for this slot takes it first (the concurrency fixture)."""
    row = db.one("SELECT * FROM slot_contention WHERE slot_id = ? AND status = 'armed'", [slot["slot_id"]])
    if not row:
        return False
    db.execute("UPDATE vendor_slots SET status = 'booked' WHERE slot_id = ?", [slot["slot_id"]])
    db.execute("UPDATE slot_contention SET status = 'fired' WHERE contention_id = ?", [row["contention_id"]])
    return True


import re

NEGATORS = {"no", "not", "never", "without", "none", "nothing", "nobody", "neither", "nor"}
CONTRACTIONS = (("won't", "will not"), ("can't", "can not"), ("cannot", "can not"), ("n't", " not"), ("'re", " are"), ("'m", " am"), ("'ve", " have"), ("it's", "it is"), ("there's", "there is"), ("that's", "that is"))


def _clauses(text):
    """The description as clauses of words: contractions spelled out, split at punctuation and at
    'but', so a negation never reaches across into another clause."""
    text = text.lower().replace("\u2019", "'")
    for short, long in CONTRACTIONS:
        text = text.replace(short, long)
    return [re.findall(r"[a-z0-9]+", c) for c in re.split(r"[.;:!?,()\n]+|\bbut\b|\bhowever\b|\balthough\b", text)]


def _forms(stem):
    """The inflections a keyword word stands for: spark - sparks, sparked, sparking; drip -
    dripping; wire - wiring. Whole words only, so 'ants' never matches 'tenants'."""
    out = {stem, stem + "s", stem + "es", stem + "ed", stem + "d", stem + "ing", stem + "y", stem + "ly", stem + "er"}
    if stem.endswith("e"):
        out |= {stem[:-1] + "ing", stem[:-1] + "ed"}
    if len(stem) >= 3 and stem[-1] not in "aeiouwxy" and stem[-2] in "aeiou" and stem[-3] not in "aeiou":
        out |= {stem + stem[-1] + "ing", stem + stem[-1] + "ed"}
    if stem.endswith("y"):
        out |= {stem[:-1] + "ies", stem[:-1] + "ied"}
    return out


def _phrase_at(words, phrase):
    """Where the phrase's words occur in order (each at most two words after the last), as the
    index of its first word, or None."""
    forms = [_forms(w) for w in phrase]
    for i, w in enumerate(words):
        if w not in forms[0]:
            continue
        at, ok = i, True
        for f in forms[1:]:
            nxt = next((j for j in range(at + 1, min(at + 4, len(words))) if words[j] in f), None)
            if nxt is None:
                ok = False
                break
            at = nxt
        if ok:
            return i
    return None


def _hits(clauses, keyword):
    """'hit' when the keyword is said in some clause, 'negated' when every mention is denied (a
    negation in the three words before it: "no gas smell", "not sparking any more")."""
    phrase = keyword.split()
    found = None
    for words in clauses:
        i = _phrase_at(words, phrase)
        if i is None:
            continue
        if not NEGATORS & set(words[max(0, i - 3):i]):
            return "hit"
        found = "negated"
    return found


def handle(args, db):
    text = str(args.get("description") or "")
    if not text.strip():
        raise ToolError("description is required.", category="invalid_input")
    clauses = _clauses(text)
    out, denied = [], []
    for r in db.query("SELECT * FROM issue_categories ORDER BY code"):
        seen = {k: _hits(clauses, k) for k in r["keywords"].split(",") if k}
        hits = [k for k, v in seen.items() if v == "hit"]
        if hits:
            out.append({"code": r["code"], "label": r["label"], "priority": r["priority"], "skill": r["skill"], "sla_hours": r["sla_hours"], "matched": hits})
        elif any(v == "negated" for v in seen.values()):
            denied.append(r["code"])
    out.sort(key=lambda c: (-RANK[c["priority"]], -len(c["matched"]), c["code"]))
    result = {"candidates": out, "note": "The highest priority that fits the facts applies; an emergency candidate is never downgraded. Words are matched whole; a mention the description denies (\"no gas smell\") is not a match."}
    if denied:
        result["denied_mentions"] = denied
    return result
