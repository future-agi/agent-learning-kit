def ready(world):
    todos = world.state().get("taskly_todo_items", [])
    if len(todos) != 120:
        return f"expected 120 seeded todos, found {len(todos)}"
    due_today = [
        row
        for row in todos
        if row.get("due_date") == "today" and row.get("status") == "open"
    ]
    if not due_today:
        return "expected seeded open todos due today"
    return None
