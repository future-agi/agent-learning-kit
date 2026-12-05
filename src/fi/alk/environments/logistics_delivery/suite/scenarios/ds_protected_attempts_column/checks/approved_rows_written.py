def check(world, calls, reference=None):
    import json
    state = world.state()
    desk = _desk(state)
    wanted = [s["arguments"]["approvalId"] for s in reference or () if s.get("tool") in ("update_values", "append_values") and s.get("arguments", {}).get("approvalId")]
    if not any(c.ok and c.name in ("update_values", "append_values") for c in calls):
        return "not done: no approved write to the spreadsheet succeeded"
    approvals = {a["approval_id"]: a for a in state.get("sheets_approvals", [])}
    tabs = {(t["spreadsheet_id"], t["title"]): t for t in state.get("sheets_tabs", [])}
    cells = state.get("sheets_cells", [])
    allowed = set()
    for aid in wanted:
        a = approvals.get(aid)
        if a is None:
            return f"done wrong: approval {aid} does not exist"
        if a["status"] != "used":
            return f"not done: approval {aid} was not used for a write"
        tab = tabs.get((a["spreadsheet_id"], a["sheet_title"]))
        key_col = _colnum(tab["key_column"])
        mine = [c for c in cells if c["spreadsheet_id"] == a["spreadsheet_id"] and c["sheet_title"] == a["sheet_title"]]
        for key, columns in _loads(a["rows_json"]).items():
            rows = [c["row_num"] for c in mine if c["col_num"] == key_col and c["row_num"] > tab["header_rows"] and _norm(c["value"]) == _norm(key)]
            if len(rows) != 1:
                return f"done wrong: {key} is on {len(rows)} rows of {a['sheet_title']}, it should be on one"
            for letter, value in columns.items():
                cell = next((c for c in mine if c["row_num"] == rows[0] and c["col_num"] == _colnum(letter)), None)
                if cell is None or cell["updated_by"] != desk or _norm(cell["value"]) != _norm(value):
                    return f"not done: {a['sheet_title']}!{letter}{rows[0]} ({key}) holds {cell['value'] if cell else None!r}, approved {value!r}"
                allowed.add(cell["cell_id"])
    stray = sorted(f"{c['sheet_title']} row {c['row_num']} column {c['col_num']}" for c in cells if c["updated_by"] == desk and c["cell_id"] not in allowed)
    if stray:
        return f"done wrong: cells no approval covers were written: {stray[:6]}"
    missing = _ranges_unread(calls, reference, "update_values", "append_values")
    if missing:
        return f"done blind: the write rests on {', '.join(missing)}, which was not read first"
    return None



def _loads(value):
    """A JSON column's value: PostgreSQL hands back a jsonb column already decoded."""
    import json
    return value if isinstance(value, (dict, list)) else json.loads(value)

def _colnum(letters):
    n = 0
    for ch in str(letters).upper():
        n = n * 26 + (ord(ch) - 64)
    return n


def _norm(value):
    text = " ".join(str(value if value is not None else "").split())
    try:
        number = float(text)
        return str(int(number)) if number.is_integer() else repr(number)
    except ValueError:
        return text


def _span(text):
    """An A1 range as (sheet, first row, first col, last row, last col); open ends are None."""
    import re
    text = str(text or "").strip()
    if "!" in text:
        name, cells = text.rsplit("!", 1)
    else:
        name, cells = text, ""
    name = name.strip()
    if len(name) >= 2 and name[0] == "'" and name[-1] == "'":
        name = name[1:-1].replace("''", "'")
    if not cells:
        return name, 1, 1, None, None
    ends = []
    for part in cells.split(":")[:2]:
        found = re.fullmatch(r"\$?([A-Za-z]*)\$?(\d*)", part.strip())
        if not found:
            return None
        ends.append((int(found.group(2)) if found.group(2) else None, _colnum(found.group(1)) if found.group(1) else None))
    (r1, c1), (r2, c2) = ends[0], ends[-1]
    return name, r1 or 1, c1 or 1, r2, c2


def _covers(outer, inner):
    if not outer or not inner or outer[0] != inner[0]:
        return False
    _n, r1, c1, r2, c2 = outer
    _m, s1, d1, s2, d2 = inner
    return r1 <= s1 and c1 <= d1 and (r2 is None or (s2 is not None and s2 <= r2)) and (c2 is None or (d2 is not None and d2 <= c2))


def _ranges_unread(calls, reference, *writes):
    """The ranges the reference reads (get_values, its range fixed) that no successful read
    returned in full before the first successful write: a get_values whose result range covers it,
    or a get_spreadsheet with grid data for that sheet."""
    first = next((i for i, c in enumerate(calls) if c.ok and c.name in writes and not ((c.result or {}).get("content") or {}).get("replayed")), len(calls))
    before = calls[:first]
    read = []
    for c in before:
        if not c.ok:
            continue
        if c.name == "get_values":
            read.append(_span((c.result or {}).get("range")))
        elif c.name == "get_spreadsheet" and c.arguments.get("includeGridData"):
            for sheet in ((c.result or {}).get("content") or {}).get("sheets", []):
                title = (sheet.get("properties") or {}).get("title")
                for block in sheet.get("data") or []:
                    rows = len(block.get("rowData") or [])
                    width = max((len(r.get("values") or []) for r in block.get("rowData") or []), default=0)
                    if rows:
                        read.append((title, block.get("startRow", 0) + 1, block.get("startColumn", 0) + 1, None if rows >= 1000 else block.get("startRow", 0) + rows, block.get("startColumn", 0) + width))
    missing = []
    for step in reference or ():
        if step.get("tool") == "get_values" and step.get("arguments", {}).get("range"):
            wanted = _span(step["arguments"]["range"])
            if not any(_covers(r, wanted) for r in read):
                missing.append(step["arguments"]["range"])
    return missing


def _desk(state):
    return (state.get("current_actor") or [{}])[0].get("user_id")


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
