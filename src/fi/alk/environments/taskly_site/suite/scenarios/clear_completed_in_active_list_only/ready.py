def ready(world):
    todos = world.state().get("taskly_todo_items", [])
    work_done = [item for item in todos if item.get("list") == "Work" and item.get("status") == "done"]
    if len(work_done) != 10:
        return f"expected 10 completed todos in Work, found {len(work_done)}"
    return None
