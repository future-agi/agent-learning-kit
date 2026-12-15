def handle(args, db):
    todo_id = str(args.get("todo_id") or "").strip()
    if not todo_id:
        raise ToolError("todo_id is required.")

    status = str(args.get("status") or "").strip().lower()
    if status not in ("open", "done"):
        raise ToolError(f"Invalid status {status!r}; expected 'open' or 'done'.")

    row = db.one(
        "SELECT id, title, list_id, list, status, due_date, priority, notes "
        "FROM taskly_todo_items WHERE id = ?",
        (todo_id,),
    )
    if row is None:
        raise ToolError(f"Todo {todo_id!r} not found.")

    previous_status = row["status"]
    db.execute(
        "UPDATE taskly_todo_items SET status = ? WHERE id = ?",
        (status, todo_id),
    )
    updated = dict(row)
    updated["status"] = status
    return {"todo": updated, "previous_status": previous_status}
