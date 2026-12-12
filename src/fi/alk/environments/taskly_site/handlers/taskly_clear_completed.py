def handle(args, db):
    list_ref = str(args.get("list") or "").strip()
    if not list_ref or list_ref.lower() in ("all", "*"):
        raise ToolError("Completed todos can only be cleared for one named list at a time.")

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

    done_rows = db.query(
        "SELECT id FROM taskly_todo_items WHERE list_id = ? AND status = ? ORDER BY id",
        (target["id"], "done"),
    )
    db.execute(
        "DELETE FROM taskly_todo_items WHERE list_id = ? AND status = ?",
        (target["id"], "done"),
    )
    return {
        "list_id": target["id"],
        "list": target["name"],
        "cleared_count": len(done_rows),
        "cleared_ids": [row["id"] for row in done_rows],
    }
