def ready(world):
    todos = {row["id"]: row for row in world.state().get("taskly_todo_items", [])}
    target = todos.get("t-002")
    if target is None or target.get("status") != "open":
        return "expected t-002 to start open"
    return None
