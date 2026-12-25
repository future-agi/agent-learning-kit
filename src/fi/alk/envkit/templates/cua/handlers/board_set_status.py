def handle(args, db):
    card_id = str(args.get("card_id") or "").strip()
    if not card_id:
        raise ToolError("card_id is required.")

    status = str(args.get("status") or "").strip().lower()
    if status not in ("open", "done"):
        raise ToolError(f"Invalid status {status!r}; expected 'open' or 'done'.")

    row = db.one(
        "SELECT id, title, column_name, status, note FROM board_cards WHERE id = ?",
        (card_id,),
    )
    if row is None:
        raise ToolError(f"Card {card_id!r} not found.")

    note = row["note"] if args.get("note") is None else str(args.get("note"))
    db.execute(
        "UPDATE board_cards SET status = ?, note = ? WHERE id = ?",
        (status, note, card_id),
    )
    updated = dict(row)
    updated["status"] = status
    updated["note"] = note
    return {"card": updated, "previous_status": row["status"]}
