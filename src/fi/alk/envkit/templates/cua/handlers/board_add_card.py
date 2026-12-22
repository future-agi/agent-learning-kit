import re


def handle(args, db):
    title = str(args.get("title") or "").strip()
    if not title:
        raise ToolError("Card title must not be empty.")

    column = str(args.get("column") or "").strip()
    if not column:
        raise ToolError("Column name is required.")

    note = str(args.get("note") or "").strip()

    existing = db.query("SELECT id FROM board_cards")
    max_num = 0
    for row in existing:
        match = re.fullmatch(r"c-(\d+)", str(row["id"]))
        if match:
            max_num = max(max_num, int(match.group(1)))
    new_id = f"c-{max_num + 1:03d}"

    db.execute(
        "INSERT INTO board_cards (id, title, column_name, status, note) "
        "VALUES (?, ?, ?, ?, ?)",
        (new_id, title, column, "open", note),
    )
    return {
        "card": {
            "id": new_id,
            "title": title,
            "column_name": column,
            "status": "open",
            "note": note,
        }
    }
