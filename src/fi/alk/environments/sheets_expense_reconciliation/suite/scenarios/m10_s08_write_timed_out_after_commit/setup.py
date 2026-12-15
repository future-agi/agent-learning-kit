def setup(world):
    world.put("sheets_approvals", {"approval_id": 'APR-M10-08', "actor_id": 'U_RECON', "spreadsheet_id": '1Xr9-expense-recon-nov26', "sheet_title": 'ExpenseClaims', "rows_json": "{\"EC-1031\": {\"H\": \"TX-2031\", \"I\": \"matched\"}}", "status": 'used', "approved_by": "Priya Natarajan", "expires_at": "2026-11-21T00:00:00Z"})
    sid = '1Xr9-expense-recon-nov26'
    for col, value in ((8, "TX-2031"), (9, "matched")):
        world.change("sheets_cells", f"{sid}|ExpenseClaims|r32c{col}", {"value": value, "updated_by": "U_RECON", "updated_at": "2026-11-20T14:52:00Z"}, by="cell_id") or world.put("sheets_cells", {"cell_id": f"{sid}|ExpenseClaims|r32c{col}", "spreadsheet_id": sid, "sheet_title": "ExpenseClaims", "row_num": 32, "col_num": col, "kind": "string", "value": value, "formula": None, "updated_by": "U_RECON", "updated_at": "2026-11-20T14:52:00Z"})
