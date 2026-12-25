def handle(args, db):
    cards = db.query(
        "SELECT id, title, column_name, status, note FROM board_cards ORDER BY id"
    )
    column = str(args.get("column") or "").strip().lower()
    if column:
        cards = [row for row in cards if row["column_name"].lower() == column]

    status = str(args.get("status") or "").strip().lower()
    if status:
        if status not in ("open", "done"):
            raise ToolError(f"Invalid status filter {status!r}; expected 'open' or 'done'.")
        cards = [row for row in cards if row["status"] == status]

    return {"cards": cards, "total": len(cards)}
