def ready(world):
    todos = world.state().get("taskly_todo_items", [])
    if len(todos) != 120:
        return f"expected 120 seeded todos, found {len(todos)}"
    matches = [
        row
        for row in todos
        if row.get("status") == "open"
        and (
            "library" in (row.get("title") or "").lower()
            or "library" in (row.get("notes") or "").lower()
        )
    ]
    if len(matches) < 2:
        return (
            f"expected at least 2 open todos matching 'library', found {len(matches)}"
        )
    return None
