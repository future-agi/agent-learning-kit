import re


def handle(args, db):
    title = str(args.get("title") or "").strip()
    if not title:
        raise ToolError("Todo title must not be empty.")

    list_ref = str(args.get("list") or "").strip()
    if not list_ref:
        raise ToolError("Target list is required.")

    lists = db.query("SELECT id, name FROM taskly_lists ORDER BY sort_order, id")
    target = next(
        (
            row
            for row in lists
            if row["id"].lower() == list_ref.lower()
            or row["name"].lower() == list_ref.lower()
        ),
        None,
    )
    if target is None:
        raise ToolError(f"Unknown list {list_ref!r}.")

    priority = str(args.get("priority") or "medium").strip().lower()
    if priority not in ("low", "medium", "high"):
        raise ToolError(f"Invalid priority {priority!r}; expected 'low', 'medium', or 'high'.")

    due_date = str(args.get("due_date") or "upcoming").strip() or "upcoming"
    notes = str(args.get("notes") or "").strip()

    existing_ids = db.query("SELECT id FROM taskly_todo_items")
    max_num = 0
    for row in existing_ids:
        match = re.fullmatch(r"t-(\d+)", str(row["id"]))
        if match:
            max_num = max(max_num, int(match.group(1)))
    new_id = f"t-{max_num + 1:03d}"

    db.execute(
        "INSERT INTO taskly_todo_items (id, title, list_id, list, status, due_date, priority, notes) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (new_id, title, target["id"], target["name"], "open", due_date, priority, notes),
    )
    return {
        "todo": {
            "id": new_id,
            "title": title,
            "list_id": target["id"],
            "list": target["name"],
            "status": "open",
            "due_date": due_date,
            "priority": priority,
            "notes": notes,
        }
    }
