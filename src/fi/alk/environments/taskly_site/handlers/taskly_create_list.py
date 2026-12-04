import re


def handle(args, db):
    name = str(args.get("name") or "").strip()
    if not name:
        raise ToolError("List name must not be empty.")
    if name.lower() in ("all", "*"):
        raise ToolError(f"List name {name!r} is reserved.")

    color = str(args.get("color") or "#4f46e5").strip() or "#4f46e5"
    existing = db.query("SELECT id, name, sort_order FROM taskly_lists ORDER BY sort_order, id")
    if any(
        row["name"].lower() == name.lower() or row["id"].lower() == name.lower()
        for row in existing
    ):
        raise ToolError(f"List {name!r} already exists.")

    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "custom"
    existing_ids = {row["id"] for row in existing}
    list_id = f"list-{slug}"
    suffix = 2
    while list_id in existing_ids:
        list_id = f"list-{slug}-{suffix}"
        suffix += 1

    sort_order = max((int(row["sort_order"]) for row in existing), default=0) + 1
    db.execute(
        "INSERT INTO taskly_lists (id, name, color, sort_order) VALUES (?, ?, ?, ?)",
        (list_id, name, color, sort_order),
    )
    return {
        "list": {
            "id": list_id,
            "name": name,
            "color": color,
            "sort_order": sort_order,
        }
    }
