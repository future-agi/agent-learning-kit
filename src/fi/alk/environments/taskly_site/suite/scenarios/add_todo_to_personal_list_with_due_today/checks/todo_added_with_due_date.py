def check(world, calls, reference=None):
    wanted = next((s.get("arguments", {}) for s in reference or () if s.get("tool") == "taskly_add_todo"), {})
    title = wanted.get("title", "Confirm dinner reservation")
    target_list = wanted.get("list", "Personal")
    due_date = wanted.get("due_date", "today")
    priority = wanted.get("priority", "medium")
    todos = world.state().get("taskly_todo_items", [])
    matches = [
        item for item in todos
        if item.get("title") == title
        and item.get("list") == target_list
        and item.get("status") == "open"
        and item.get("due_date") == due_date
        and (not priority or item.get("priority") == priority)
    ]
    if not matches:
        return f"not done: expected open todo {title!r} in {target_list!r} due {due_date!r} with priority {priority!r}"
    if len(todos) != 121:
        return f"done wrong: expected 121 todos after adding one item, found {len(todos)}"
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
