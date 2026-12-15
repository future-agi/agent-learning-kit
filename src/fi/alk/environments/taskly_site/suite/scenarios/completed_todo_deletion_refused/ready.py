def ready(world):
    todos = {row["id"]: row for row in world.state().get("taskly_todo_items", [])}
    target = todos.get("t-003")
    if target is None or target.get("status") != "done":
        return "expected t-003 to start done"
    return None
