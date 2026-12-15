def setup(world):
    world.change("session_caller", "default", {"employee_id": 'E22'}, by="id")
    # Jonas Weber inserted a Workplace Experience row above Facilities after the preview: rows from 6 move down one.
    for cell in world.state()["sheets_cells"]:
        if cell["sheet_title"] == "CostCenters" and cell["row_num"] >= 6:
            changes = {"row_num": cell["row_num"] + 1}
            if cell["kind"] == "formula":
                changes["formula"] = f"=D{cell['row_num'] + 1}-E{cell['row_num'] + 1}-F{cell['row_num'] + 1}"
            world.change("sheets_cells", cell["cell_id"], changes, by="cell_id")
    sid = '1Bq7-budget-tracker-fy27q1'
    row = [("CC-305", "string"), ("Workplace Experience (planned)", "string"), ("Ingrid Solberg", "string"), ("0", "number"), ("0", "number"), ("0", "number")]
    for col, (value, kind) in enumerate(row, start=1):
        world.put("sheets_cells", {"cell_id": f"{sid}|CostCenters|ins6c{col}", "spreadsheet_id": sid, "sheet_title": "CostCenters", "row_num": 6, "col_num": col, "kind": kind, "value": value, "formula": None, "updated_by": "U_E23", "updated_at": "2026-11-20T14:30:00Z"})
    world.put("sheets_cells", {"cell_id": f"{sid}|CostCenters|ins6c7", "spreadsheet_id": sid, "sheet_title": "CostCenters", "row_num": 6, "col_num": 7, "kind": "formula", "value": "0", "formula": "=D6-E6-F6", "updated_by": "U_E23", "updated_at": "2026-11-20T14:30:00Z"})
    world.put("sheets_approvals", {"approval_id": 'APR-T03', "actor_id": "U_PDESK", "spreadsheet_id": '1Bq7-budget-tracker-fy27q1', "sheet_title": 'CostCenters', "rows_json": '{"CC-300": {"H": "RSV-5016", "I": "verified"}}', "status": 'approved', "approved_by": "Priya Raman", "expires_at": "2026-11-21T00:00:00Z"})
