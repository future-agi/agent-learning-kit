def handle(args, db):
    card_id = str(args.get("card_id") or "").strip()
    if not card_id:
        raise ToolError("card_id is required.")

    row = db.one(
        "SELECT id, title, column_name, status FROM board_cards WHERE id = ?",
        (card_id,),
    )
    if row is None:
        raise ToolError(f"Card {card_id!r} not found.")

    if row["status"] == "done":
        raise ToolError(
            f"Completed card {card_id!r} cannot be deleted directly."
        )

    db.execute("DELETE FROM board_cards WHERE id = ?", (card_id,))
    return {"deleted": card_id, "title": row["title"]}
