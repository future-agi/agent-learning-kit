def ready(world):
    todos = world.state().get("taskly_todo_items", [])
    if len(todos) != 120:
        return f"expected 120 seeded todos, found {len(todos)}"
    target = next((row for row in todos if row.get("id") == "t-011"), None)
    if target is None or target.get("status") != "open":
        return "expected t-011 to start open"
    return None
