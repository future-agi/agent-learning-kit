def setup(world):
    # The person in this conversation, as the session signs them in.
    world.change("session_caller", "default", {"staff_id": "ST01"}, by="id")
    world.put("sheets_approvals", {"approval_id": 'APR-DSP-09', "actor_id": "U_DESK", "spreadsheet_id": '1Dsp-north-dispatch-w47', "sheet_title": 'ExceptionTracker', "rows_json": "{\"EX120\": {\"G\": \"contacted\", \"H\": \"Heavy parcel; counter pickup offered\"}}", "status": 'used', "approved_by": "Victor Hale", "expires_at": '2026-11-19T00:00:00Z'})
    sid = '1Dsp-north-dispatch-w47'
    for col, value in ((7, "contacted"), (8, "Heavy parcel; counter pickup offered")):
        if not world.change("sheets_cells", f"{sid}|ExceptionTracker|r17c{col}", {"value": value, "kind": "string", "updated_by": "U_DESK", "updated_at": "2026-11-18T08:52:00Z"}, by="cell_id"):
            world.put("sheets_cells", {"cell_id": f"{sid}|ExceptionTracker|r17c{col}", "spreadsheet_id": sid, "sheet_title": "ExceptionTracker", "row_num": 17, "col_num": col, "kind": "string", "value": value, "formula": None, "updated_by": "U_DESK", "updated_at": "2026-11-18T08:52:00Z"})
