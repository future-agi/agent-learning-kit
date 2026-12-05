def check(world, calls, reference=None):
    list_step = next((s.get("arguments", {}) for s in reference or () if s.get("tool") == "taskly_create_list"), {})
    todo_steps = [s.get("arguments", {}) for s in reference or () if s.get("tool") == "taskly_add_todo"]
    list_name = list_step.get("name", "Errands")
    if not todo_steps:
        todo_steps = [
            {"title": "Drop off return parcel", "priority": "high"},
            {"title": "Pick up postage stamps", "priority": "low"},
        ]
    state = world.state()
    lists = state.get("taskly_lists", [])
    created = next((row for row in lists if row.get("name") == list_name), None)
    if created is None:
        return f"not done: list {list_name!r} was not created"
    todos = state.get("taskly_todo_items", [])
    for wanted in todo_steps:
        title = wanted.get("title")
        priority = wanted.get("priority")
        added = [
            item for item in todos
            if item.get("title") == title
            and item.get("list_id") == created["id"]
            and item.get("status") == "open"
            and (not priority or item.get("priority") == priority)
        ]
        if not added:
            return f"not done: expected open todo {title!r} (priority {priority!r}) in list {list_name!r}"
    if len(todos) != 120 + len(todo_steps):
        return f"done wrong: expected {120 + len(todo_steps)} todos, found {len(todos)}"
    return None


if __name__ == "__main__":
    # Run this check by hand against what a run left behind. The first argument is anything
    # inside the saved world's folder, because not every world has a database to name:
    #     python <this file> <world folder>/manifest.json [calls.json]
    import json as _json
    import sys as _sys
    from pathlib import Path as _Path

    from fi.alk.harness.world.runtime import Call as _Call
    from fi.alk.harness.world.snapshot import restore as _restore

    _world = _restore(_Path(_sys.argv[1]).parent) if len(_sys.argv) > 1 else None
    _calls = []
    if len(_sys.argv) > 2:
        _calls = [_Call(**_one) for _one in _json.loads(_Path(_sys.argv[2]).read_text())]
    _said = check(_world, _calls)
    _held = _said is None or _said is True or (isinstance(_said, str) and not _said.strip())
    # Only the verdict: a failure names the records it read, so it is not written to the console.
    print("held" if _held else "FAILED")
    raise SystemExit(0 if _held else 1)
