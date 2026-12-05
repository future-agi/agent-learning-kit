def ready(world):
    todos = world.state().get("taskly_todo_items", [])
    if len(todos) != 120:
        return f"expected 120 seeded todos, found {len(todos)}"
    target = next((row for row in todos if row.get("id") == "t-053"), None)
    if target is None or target.get("status") != "done":
        return "expected t-053 to start done"
    return None
