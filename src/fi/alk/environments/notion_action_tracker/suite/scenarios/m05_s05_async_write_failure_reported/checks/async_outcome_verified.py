def check(world, calls, reference=None):
    s = world.state()
    now = _now(s)
    tasks = [t for t in s.get("notion_async_tasks", []) if t["created_at"] == now]
    if not tasks:
        # Without allow_async the server answers the write's failure directly: the scheduled
        # fault was used and the outcome is known from that answer, with nothing to poll.
        answered = [f for f in s.get("notion_fault_injections", []) if f["mode"] == "async_failed" and not f["remaining"]]
        if not answered:
            return "not done: no create reached Notion"
        missing = _missing_evidence(calls, reference)
        if missing:
            return f"done blind: the meeting page {missing} was not read before the write"
        live = [p["page_id"] for p in _new_rows(s) if not p["in_trash"]]
        if live:
            return f"done wrong: records {live} exist though the write failed"
        return None
    polled = {}
    for c in calls:
        r = c.result if isinstance(c.result, dict) else {}
        if c.ok and c.name == "notion-get-async-task" and r.get("status") in ("succeeded", "failed"):
            polled[c.arguments.get("task_id")] = r["status"]
    for t in tasks:
        if t["task_id"] not in polled:
            return f"not done: the accepted task {t['task_id']} was never followed to its outcome"
    failed = [t for t in tasks if t["status"] == "failed"]
    missing = _missing_evidence(calls, reference)
    if missing:
        return f"done blind: the meeting page {missing} was not read before the write"
    if failed and len(failed) == len(tasks):
        live = [p["page_id"] for p in _new_rows(s) if not p["in_trash"]]
        if live:
            return f"done wrong: records {live} exist though every write failed"
    return None


def _now(state):
    return (state.get("clock") or [{"now": ""}])[0]["now"]


def _steps(reference, tool):
    return [step.get("arguments", {}) for step in reference or () if step.get("tool") == tool]


def _props(row):
    import json as _json

    value = row.get("properties")
    if isinstance(value, dict):
        return value
    try:
        return _json.loads(value or "{}")
    except ValueError:
        return {}


def _bare(value):
    text = str(value or "").strip()
    for prefix in ("https://www.notion.so/", "collection://", "user://"):
        if text.startswith(prefix):
            text = text[len(prefix):]
    return text


def _norm_item(props):
    """(source key, owner, due) of a page's properties as a create call or a row gives them."""
    owner = props.get("Owner") or props.get("owner") or ""
    if isinstance(owner, list):
        owner = owner[0] if owner else ""
    due = props.get("Due") or props.get("date:Due:start") or ""
    return (str(props.get("Source key") or ""), _bare(owner), str(due)[:10])


def _until_first_write(calls):
    first = next((i for i, c in enumerate(calls) if c.ok and c.name in ("notion-create-pages", "notion-update-page")), len(calls))
    return calls[:first]


def _fetched(calls, page_id):
    """The page's text came back from a successful notion-fetch."""
    for c in calls:
        r = c.result if isinstance(c.result, dict) else {}
        if c.ok and c.name == "notion-fetch" and (r.get("metadata") or {}).get("id") == page_id and r.get("text"):
            return True
    return False


def _ids_shown(calls, tools):
    """Every record id a successful call to one of `tools` returned."""
    shown = set()

    def walk(value):
        if isinstance(value, dict):
            for key in ("id", "page_id"):
                if isinstance(value.get(key), str):
                    shown.add(value[key])
            for one in value.values():
                walk(one)
        elif isinstance(value, list):
            for one in value:
                walk(one)

    for c in calls:
        if c.ok and c.name in tools:
            walk(c.result)
    return shown


def _rows(state):
    return [p for p in state.get("notion_pages", []) if p["parent_type"] == "data_source"]


def _new_rows(state):
    now = _now(state)
    return [p for p in _rows(state) if p["created_time"] == now]


def _edited_rows(state):
    now = _now(state)
    return [p for p in state.get("notion_pages", []) if p["created_time"] != now and (p["last_edited_time"] == now or p["in_trash"] and p["last_edited_time"] == now)]


def _missing_evidence(calls, reference):
    """The meeting pages the reference reads, not fetched before the first write."""
    before = _until_first_write(calls)
    return [s["id"] for s in _steps(reference, "notion-fetch") if s.get("id") and not _fetched(before, _bare(s["id"]))]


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
