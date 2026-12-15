def setup(world):
    # Tom Becker inserted a late claim above EC-1020 after the preview: every row from 21 moves down one.
    for cell in world.state()["sheets_cells"]:
        if cell["sheet_title"] == "ExpenseClaims" and cell["row_num"] >= 21:
            changes = {"row_num": cell["row_num"] + 1}
            if cell["kind"] == "formula":
                changes["formula"] = f"=ROUND(E{cell['row_num'] + 1}*100,0)"
            world.change("sheets_cells", cell["cell_id"], changes, by="cell_id")
    sid = '1Xr9-expense-recon-nov26'
    late = ["EC-1041", "Ben Okafor", "2026-11-19", "Sweetgreen", "16.40", "USD", "TRUE", "", "pending"]
    kinds = ["string", "string", "string", "string", "number", "string", "bool", "string", "string"]
    for col, (value, kind) in enumerate(zip(late, kinds), start=1):
        if value:
            world.put("sheets_cells", {"cell_id": f"{sid}|ExpenseClaims|late21c{col}", "spreadsheet_id": sid, "sheet_title": "ExpenseClaims", "row_num": 21, "col_num": col, "kind": kind, "value": value, "formula": None, "updated_by": "U_TOM", "updated_at": "2026-11-20T14:40:00Z"})
    world.put("sheets_cells", {"cell_id": f"{sid}|ExpenseClaims|late21c10", "spreadsheet_id": sid, "sheet_title": "ExpenseClaims", "row_num": 21, "col_num": 10, "kind": "formula", "value": "1640", "formula": "=ROUND(E21*100,0)", "updated_by": "U_TOM", "updated_at": "2026-11-20T14:40:00Z"})
    world.put("sheets_approvals", {"approval_id": 'APR-M10-04', "actor_id": 'U_RECON', "spreadsheet_id": '1Xr9-expense-recon-nov26', "sheet_title": 'ExpenseClaims', "rows_json": "{\"EC-1020\": {\"H\": \"TX-2020\", \"I\": \"matched\"}, \"EC-1021\": {\"H\": \"TX-2021\", \"I\": \"matched\"}}", "status": 'approved', "approved_by": "Priya Natarajan", "expires_at": "2026-11-21T00:00:00Z"})
