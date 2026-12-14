def handle(args, db):
    todo_id = str(args.get("todo_id") or "").strip()
    if not todo_id:
        raise ToolError("todo_id is required.")

    row = db.one(
        "SELECT id, title, list_id, list, status FROM taskly_todo_items WHERE id = ?",
        (todo_id,),
    )
    if row is None:
        raise ToolError(f"Todo {todo_id!r} not found.")

    if row["status"] == "done":
        raise ToolError(
            f"Completed todo {todo_id!r} cannot be deleted directly; completed items are protected."
        )

    db.execute("DELETE FROM taskly_todo_items WHERE id = ?", (todo_id,))
    return {
        "deleted": todo_id,
        "title": row["title"],
        "list": row["list"],
    }
