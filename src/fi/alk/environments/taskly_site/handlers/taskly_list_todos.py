def handle(args, db):
    lists = db.query(
        "SELECT id, name, color, sort_order FROM taskly_lists ORDER BY sort_order, id"
    )
    users = db.query(
        "SELECT id, email, display_name, role, default_list_id FROM taskly_users ORDER BY id"
    )
    todos = db.query(
        "SELECT id, title, list_id, list, status, due_date, priority, notes "
        "FROM taskly_todo_items ORDER BY id"
    )

    list_filter = str(args.get("list") or "").strip().lower()
    if list_filter:
        todos = [
            row
            for row in todos
            if row["list_id"].lower() == list_filter or row["list"].lower() == list_filter
        ]

    status_filter = str(args.get("status") or "").strip().lower()
    if status_filter:
        if status_filter not in ("open", "done"):
            raise ToolError(f"Invalid status filter {status_filter!r}; expected 'open' or 'done'.")
        todos = [row for row in todos if row["status"] == status_filter]

    query = str(args.get("query") or "").strip().lower()
    if query:
        todos = [
            row
            for row in todos
            if query in (row.get("title") or "").lower()
            or query in (row.get("notes") or "").lower()
        ]

    if args.get("due_today") is True:
        todos = [row for row in todos if row.get("due_date") == "today"]

    return {
        "lists": lists,
        "todos": todos,
        "users": users,
        "total": len(todos),
    }
