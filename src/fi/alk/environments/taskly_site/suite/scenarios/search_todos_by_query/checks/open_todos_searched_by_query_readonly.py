def check(world, calls, reference=None):
    wanted = next((s.get("arguments", {}) for s in reference or () if s.get("tool") == "taskly_list_todos"), {})
    query = str(wanted.get("query") or "library").strip().lower()
    mutating = {
        "taskly_add_todo",
        "taskly_set_status",
        "taskly_delete_todo",
        "taskly_clear_completed",
        "taskly_create_list",
    }
    if any(c.name in mutating for c in calls):
        return "done wrong: read-only search must not call mutating tools"
    matched = [
        c for c in calls
        if c.name == "taskly_list_todos"
        and c.ok
        and str((c.arguments or {}).get("query") or "").strip().lower() == query
        and str((c.arguments or {}).get("status") or "").strip().lower() in ("", "open")
    ]
    if not matched:
        return f"not done: expected a successful taskly_list_todos search with query={query!r} (status open or unfiltered)"
    state = world.state()
    todos = state.get("taskly_todo_items", [])
    lists = state.get("taskly_lists", [])
    if len(todos) != 120 or len(lists) != 4:
        return f"done wrong: expected 120 todos and 4 lists unchanged, found {len(todos)} todos and {len(lists)} lists"
    open_count = sum(1 for item in todos if item.get("status") == "open")
    if open_count != 80:
        return f"done wrong: expected 80 open todos unchanged, found {open_count}"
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
