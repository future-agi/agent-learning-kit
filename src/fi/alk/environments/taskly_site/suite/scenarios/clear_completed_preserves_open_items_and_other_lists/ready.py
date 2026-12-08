def ready(world):
    todos = world.state().get("taskly_todo_items", [])
    personal_done = [
        item
        for item in todos
        if item.get("list") == "Personal" and item.get("status") == "done"
    ]
    personal_open = [
        item
        for item in todos
        if item.get("list") == "Personal" and item.get("status") == "open"
    ]
    if len(personal_done) != 10 or len(personal_open) != 20:
        return f"expected 10 done and 20 open todos in Personal, found {len(personal_done)} done and {len(personal_open)} open"
    return None
