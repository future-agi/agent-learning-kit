def setup(world):
    # The person in this conversation, as the session signs them in.
    world.change("session_caller", "default", {"staff_id": "ST04"}, by="id")
    # Jade Kim inserted a late exception row above EX112 after the preview: rows from 9 move down one.
    for cell in world.state()["sheets_cells"]:
        if cell["sheet_title"] == "ExceptionTracker" and cell["row_num"] >= 9:
            changes = {"row_num": cell["row_num"] + 1}
            if cell["kind"] == "formula":
                changes["formula"] = f"=3-E{cell['row_num'] + 1}"
            world.change("sheets_cells", cell["cell_id"], changes, by="cell_id")
    sid = '1Dsp-north-dispatch-w47'
    late = [("EX123", "string"), ("P35", "string"), ("SWL410277165", "string"), ("customs_hold", "string"), ("0", "number"), ("2026-11-17", "string"), ("open", "string")]
    for col, (value, kind) in enumerate(late, start=1):
        world.put("sheets_cells", {"cell_id": f"{sid}|ExceptionTracker|late9c{col}", "spreadsheet_id": sid, "sheet_title": "ExceptionTracker", "row_num": 9, "col_num": col, "kind": kind, "value": value, "formula": None, "updated_by": "U_JADE", "updated_at": "2026-11-18T08:40:00Z"})
    world.put("sheets_cells", {"cell_id": f"{sid}|ExceptionTracker|late9c9", "spreadsheet_id": sid, "sheet_title": "ExceptionTracker", "row_num": 9, "col_num": 9, "kind": "formula", "value": "3", "formula": "=3-E9", "updated_by": "U_JADE", "updated_at": "2026-11-18T08:40:00Z"})
    world.put("sheets_approvals", {"approval_id": 'APR-DSP-02', "actor_id": "U_DESK", "spreadsheet_id": '1Dsp-north-dispatch-w47', "sheet_title": 'ExceptionTracker', "rows_json": "{\"EX117\": {\"G\": \"redelivery_booked\", \"H\": \"Gate code fixed; RD pending\"}, \"EX118\": {\"G\": \"contacted\", \"H\": \"Recipient emailed 17 Nov\"}}", "status": 'approved', "approved_by": "Victor Hale", "expires_at": '2026-11-19T00:00:00Z'})
