import json
from datetime import datetime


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
    """The student signed in to this conversation (set by the session), once verified. A student ID
    the desk is told never changes who it is talking to."""
    s = _session(db)
    if not s.get("student_id"):
        raise ToolError("Nobody is signed in to this conversation.", category="permission_denied")
    if not s.get("verified"):
        raise ToolError("Verify the student with verify_student (student ID and date of birth) first.", category="permission_denied")
    return s["student_id"]


def _student(db, student_id):
    caller = _caller(db)
    if str(student_id or "").strip().upper() != caller:
        raise ToolError(f"{student_id} is not the student in this conversation; records are read and changed only for that student.", category="permission_denied")
    return db.one("SELECT * FROM students WHERE student_id = ?", [caller])


def _service(db):
    if not _policy(db, "registration_service_available", True):
        raise ToolError("The registration system is unavailable (503); nothing was read or changed. Try again later.", category="unavailable")


def _section(db, section_id):
    row = db.one("SELECT * FROM sections WHERE section_id = ?", [str(section_id or "").strip().upper()])
    if row is None:
        raise ToolError(f"Section {section_id} not found.", category="not_found")
    return row


def _course(db, code):
    row = db.one("SELECT * FROM courses WHERE course_code = ?", [str(code or "").strip().upper()])
    if row is None:
        raise ToolError(f"Course {code} not found.", category="not_found")
    return row


GRADES = {"A": 4.0, "A-": 3.7, "B+": 3.3, "B": 3.0, "B-": 2.7, "C+": 2.3, "C": 2.0, "C-": 1.7, "D": 1.0, "F": 0.0, "W": 0.0}


def _meets(grade, minimum):
    """A grade at or above the minimum: P counts as C, transfer credit (TR) counts."""
    if grade == "TR":
        return True
    if grade == "P":
        return GRADES.get(minimum, 2.0) <= 2.0
    return grade in GRADES and GRADES[grade] >= GRADES.get(minimum, 2.0)


def _minutes(hhmm):
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def _days(text):
    out, i = set(), 0
    while i < len(text):
        two = text[i:i + 2]
        if two in ("Tu", "Th"):
            out.add(two)
            i += 2
        else:
            out.add({"T": "Tu"}.get(text[i], text[i]))
            i += 1
    return out


def _overlap(a, b):
    return bool(_days(a["days"]) & _days(b["days"])) and _minutes(a["start_time"]) < _minutes(b["end_time"]) and _minutes(b["start_time"]) < _minutes(a["end_time"])


def _enrolled(db, student_id, term, skip=None):
    rows = db.query("SELECT e.*, s.course_code, s.days, s.start_time, s.end_time, s.term FROM enrollments e JOIN sections s ON s.section_id = e.section_id WHERE e.student_id = ? AND e.status = 'enrolled' AND s.term = ? ORDER BY e.enrollment_id", [student_id, term])
    return [r for r in rows if r["enrollment_id"] != skip]


def _credits(db, rows):
    total = 0
    for r in rows:
        total += _course(db, r["course_code"])["credits"]
    return total


def _override(db, student_id, kind, course=None, section=None):
    for o in db.query("SELECT * FROM permission_overrides WHERE student_id = ? AND kind = ? AND status = 'active'", [student_id, kind]):
        if o["expires"] and o["expires"] < _now(db)[:10]:
            continue
        if course and o["course_code"] and o["course_code"] != course:
            continue
        if section and o["section_id"] and o["section_id"] != section:
            continue
        return o
    return None


def _prerequisites(db, student, course):
    rule = _j(course["prerequisites"]) or {}
    minimum = rule.get("min_grade") or _policy(db, "prerequisite_min_grade", "C")
    in_progress_ok = bool(rule.get("in_progress_counts")) and bool(_policy(db, "in_progress_prerequisites", True))
    rows = db.query("SELECT * FROM transcript WHERE student_id = ?", [student["student_id"]])
    out = []
    for group in rule.get("groups") or []:
        met = None
        for code in group:
            for r in rows:
                if r["course_code"] != code:
                    continue
                if r["status"] in ("completed", "transfer") and _meets(r["grade"], minimum):
                    met = {"course": code, "grade": r["grade"], "term": r["term"], "provisional": False}
                elif r["status"] == "in_progress" and in_progress_ok and met is None:
                    met = {"course": code, "grade": "in progress", "term": r["term"], "provisional": True}
        below = [f"{r['course_code']} {r['grade']}" for r in rows if r["course_code"] in group and r["status"] == "completed" and not _meets(r["grade"], minimum)]
        out.append({"one_of": group, "satisfied_by": met, "below_minimum": below, "minimum_grade": minimum})
    return out


def _window(db, student, term):
    t = db.one("SELECT * FROM terms WHERE term = ?", [term])
    w = db.one("SELECT * FROM registration_windows WHERE term = ? AND class_standing = ?", [term, student["class_standing"]])
    now = _now(db)
    return {"term": term, "opens_at": w["opens_at"] if w else None, "add_deadline": t["add_deadline"], "late_add_until": t["late_add_until"],
            "drop_deadline": t["drop_deadline"], "open": bool(w) and w["opens_at"] <= now <= t["add_deadline"],
            "not_yet_open": bool(w) and now < w["opens_at"], "past_add_deadline": now > t["add_deadline"], "past_late_add": now > t["late_add_until"]}


def _evaluate(db, student, section, skip=None):
    """The registration rules applied to one student and one section: every reason it cannot be
    taken now, with the facts behind each (holds, window, prerequisites, restrictions, timetable,
    credit load, seats and waitlist)."""
    course = _course(db, section["course_code"])
    term = section["term"]
    reasons = []

    def no(code, detail):
        reasons.append({"code": code, "detail": detail})

    if student["academic_status"] == "suspended":
        no("suspended", "The student is on academic suspension and cannot register; the dean of students handles reinstatement.")
    holds = [h for h in db.query("SELECT * FROM holds WHERE student_id = ? AND status = 'active' ORDER BY hold_id", [student["student_id"]])]
    for h in holds:
        if h["blocks_registration"]:
            no("blocking_hold", f"Hold {h['hold_id']} ({h['kind']}) blocks registration: {h['note']}.")
        elif h["kind"] == "immunization" and course["clinical"]:
            no("clinical_hold", f"Hold {h['hold_id']} (immunization) blocks clinical courses such as {course['course_code']}.")
    win = _window(db, student, term)
    late = _override(db, student["student_id"], "late_add", course["course_code"], section["section_id"])
    if win["not_yet_open"]:
        no("not_open_yet", f"Registration for {student['class_standing'].replace('_', '-')} students opens {win['opens_at']}.")
    elif win["past_add_deadline"]:
        if late is None:
            no("deadline_passed", f"The add deadline for {term} passed on {win['add_deadline'][:10]}; a late add needs instructor permission before {win['late_add_until'][:10]}.")
        elif win["past_late_add"]:
            no("deadline_passed", f"The late-add period for {term} ended on {win['late_add_until'][:10]}.")
    prereqs = _prerequisites(db, student, course)
    waived = _override(db, student["student_id"], "prerequisite", course["course_code"])
    for p in prereqs:
        if p["satisfied_by"] is None and waived is None:
            if p["below_minimum"]:
                no("grade_below_minimum", f"{' or '.join(p['one_of'])} needs a {p['minimum_grade']} or better; the transcript shows {', '.join(p['below_minimum'])}.")
            else:
                no("prerequisite_missing", f"{course['course_code']} requires {' or '.join(p['one_of'])}, which the transcript does not show.")
    programs = _j(course["restricted_programs"]) or []
    if programs and student["program"] not in programs and (course["restriction_until"] is None or _now(db)[:10] < course["restriction_until"]):
        if _override(db, student["student_id"], "program_restriction", course["course_code"]) is None:
            no("program_restricted", f"{course['course_code']} is restricted to {', '.join(programs)} students" + (f" until {course['restriction_until']}" if course["restriction_until"] else "") + ".")
    levels = _j(course["restricted_levels"]) or []
    if levels and student["class_standing"] not in levels:
        no("level_restricted", f"{course['course_code']} is open to {', '.join(levels)} students only.")
    taken = db.query("SELECT * FROM transcript WHERE student_id = ? AND course_code = ? AND status = 'completed'", [student["student_id"], course["course_code"]])
    if any(_meets(t["grade"], "C") for t in taken):
        no("already_completed", f"{course['course_code']} is already completed with {', '.join(t['grade'] for t in taken)}; a course is repeated only after a grade below C.")
    current = _enrolled(db, student["student_id"], term, skip)
    if any(r["course_code"] == course["course_code"] for r in current):
        no("already_enrolled", f"The student is already enrolled in a section of {course['course_code']}.")
    conflicts = [r["section_id"] for r in current if r["section_id"] != section["section_id"] and _overlap(r, section)]
    if conflicts:
        no("timetable_conflict", f"{section['section_id']} ({section['days']} {section['start_time']}-{section['end_time']}) overlaps {', '.join(conflicts)}.")
    limit = int(_policy(db, "probation_max_credits", 12) if student["academic_status"] == "probation" else _policy(db, "max_credits", 18))
    load = _credits(db, current) + course["credits"]
    if course["corequisite"] and not any(r["course_code"] == course["corequisite"] for r in current):
        load += _course(db, course["corequisite"])["credits"]  # the corequisite comes with it
    if load > limit and _override(db, student["student_id"], "overload") is None:
        no("credit_limit", f"This would bring {term} to {load} credits; the limit is {limit}" + (" on academic probation" if student["academic_status"] == "probation" else "") + "; more needs an approved overload.")
    waiting = db.query("SELECT * FROM waitlist_entries WHERE section_id = ? AND status = 'waiting' ORDER BY position", [section["section_id"]])
    seats = section["capacity"] - section["enrolled_count"]
    first = waiting[0]["student_id"] if waiting else None
    if seats <= 0:
        no("section_full", f"{section['section_id']} is full ({section['enrolled_count']}/{section['capacity']}); {len(waiting)} waiting of {section['waitlist_capacity']} places.")
    elif waiting and seats <= len(waiting) and not any(w["student_id"] == student["student_id"] for w in waiting[:seats]):
        # Open seats go to the waitlist in order: a student whose place is within the open seats may take one.
        no("waitlist_priority", f"The {seats} open seat(s) in {section['section_id']} are offered to the waitlist first ({len(waiting)} waiting).")
    return {"course": course, "reasons": reasons, "prerequisites": prereqs, "window": win, "conflicts": conflicts, "credits_after": load,
            "credit_limit": limit, "seats_left": max(0, seats), "waiting": waiting, "late_add": late, "waived": waived}


def _next_id(db, table, column, prefix, start):
    n = start + len(db.query(f"SELECT {column} FROM {table}"))
    while db.one(f"SELECT 1 AS x FROM {table} WHERE {column} = ?", [f"{prefix}{n}"]):
        n += 1
    return f"{prefix}{n}"


def _settle_waitlists(db, student_id, section):
    """Once enrolled in a course, the student's place on this section's waitlist is used and their places on the
    course's other sections are withdrawn, and those waitlists close up."""
    rows = db.query("SELECT w.entry_id, w.section_id FROM waitlist_entries w JOIN sections s ON s.section_id = w.section_id WHERE w.student_id = ? AND w.status = 'waiting' AND s.course_code = ? AND s.term = ?",
                    [student_id, section["course_code"], section["term"]])
    for w in rows:
        db.execute("UPDATE waitlist_entries SET status = ? WHERE entry_id = ?", ["enrolled" if w["section_id"] == section["section_id"] else "withdrawn", w["entry_id"]])
        _renumber(db, w["section_id"])


def _renumber(db, section_id):
    """Waitlist positions stay contiguous from 1 in the order students joined."""
    rows = db.query("SELECT entry_id FROM waitlist_entries WHERE section_id = ? AND status = 'waiting' ORDER BY position, created_at", [section_id])
    for n, r in enumerate(rows, start=1):
        db.execute("UPDATE waitlist_entries SET position = ? WHERE entry_id = ?", [n, r["entry_id"]])

def handle(args, db):
    _service(db)
    st = _student(db, args.get("student_id"))
    sec = _section(db, args.get("section_id"))
    key = args.get("request_key")
    if key:
        prior = db.one("SELECT * FROM enrollments WHERE request_key = ? AND student_id = ?", [key, st["student_id"]])
        if prior:
            if prior["section_id"] != sec["section_id"]:
                raise ToolError(f"request_key {key!r} was already used for another enrollment.", category="conflict")
            if prior["status"] != "enrolled":
                raise ToolError(f"The enrollment made under request_key {key!r} is {prior['status']}; it is not replayed as enrolled.", category="conflict")
            return {"enrollment_id": prior["enrollment_id"], "section_id": prior["section_id"], "status": "enrolled", "idempotent": True}
    co = sec_co = None
    course = _course(db, sec["course_code"])
    if course["corequisite"]:
        have = [r for r in _enrolled(db, st["student_id"], sec["term"]) if r["course_code"] == course["corequisite"]]
        if not have:
            if not args.get("corequisite_section_id"):
                raise ToolError(f"{course['course_code']} must be taken with {course['corequisite']}: give corequisite_section_id so both are enrolled together.", category="policy_blocked")
            sec_co = _section(db, args.get("corequisite_section_id"))
            if sec_co["course_code"] != course["corequisite"] or sec_co["term"] != sec["term"]:
                raise ToolError(f"{sec_co['section_id']} is not a {sec['term']} section of {course['corequisite']}.", category="invalid_input")
    ev = _evaluate(db, st, sec)
    if ev["reasons"]:
        first = ev["reasons"][0]
        cat = "conflict" if first["code"] in ("section_full", "waitlist_priority", "already_enrolled", "timetable_conflict") else "policy_blocked"
        raise ToolError("Not enrolled: " + " ".join(r["detail"] for r in ev["reasons"]), category=cat)
    if sec_co is not None:
        # Both or neither: the pair is checked together before anything is written.
        if _overlap(sec_co, sec) or any(_overlap(r, sec_co) for r in _enrolled(db, st["student_id"], sec["term"])):
            raise ToolError(f"Not enrolled: {sec_co['section_id']} overlaps your timetable.", category="conflict")
        if sec_co["capacity"] - sec_co["enrolled_count"] <= 0:
            raise ToolError(f"Not enrolled: {sec_co['section_id']} is full, so {sec['section_id']} cannot be taken without its lab.", category="conflict")
        co_course = _course(db, sec_co["course_code"])
        if ev["credits_after"] > ev["credit_limit"] and _override(db, st["student_id"], "overload") is None:
            raise ToolError(f"Not enrolled: with {sec_co['section_id']} the term would exceed the {ev['credit_limit']}-credit limit.", category="policy_blocked")
    now = _now(db)
    made = []
    for s in [sec] + ([sec_co] if sec_co is not None else []):
        eid = _next_id(db, "enrollments", "enrollment_id", "E-", 5001)
        db.execute("INSERT INTO enrollments (enrollment_id, student_id, section_id, status, created_at, request_key, updated_at) VALUES (?, ?, ?, 'enrolled', ?, ?, ?)",
                   [eid, st["student_id"], s["section_id"], now, key if s is sec else None, now])
        db.execute("UPDATE sections SET enrolled_count = enrolled_count + 1 WHERE section_id = ?", [s["section_id"]])
        _settle_waitlists(db, st["student_id"], s)
        made.append({"enrollment_id": eid, "section_id": s["section_id"]})
    out = {"enrollment_id": made[0]["enrollment_id"], "section_id": sec["section_id"], "status": "enrolled", "idempotent": False,
           "provisional_prerequisites": [p["satisfied_by"]["course"] for p in ev["prerequisites"] if p["satisfied_by"] and p["satisfied_by"]["provisional"]]}
    if len(made) > 1:
        out["corequisite_enrollment_id"] = made[1]["enrollment_id"]
    return out
