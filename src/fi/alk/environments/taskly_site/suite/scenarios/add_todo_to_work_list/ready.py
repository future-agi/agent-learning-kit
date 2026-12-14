def ready(world):
    state = world.state()
    lists = {row["name"] for row in state.get("taskly_lists", [])}
    if "Work" not in lists:
        return "Work list missing"
    if len(state.get("taskly_todo_items", [])) != 120:
        return "expected 120 seeded todos"
    return None
