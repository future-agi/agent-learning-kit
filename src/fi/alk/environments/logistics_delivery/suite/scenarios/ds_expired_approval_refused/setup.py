def setup(world):
    # The person in this conversation, as the session signs them in.
    world.change("session_caller", "default", {"staff_id": "ST05"}, by="id")
    world.put("sheets_approvals", {"approval_id": 'APR-DSP-11', "actor_id": "U_DESK", "spreadsheet_id": '1Dsp-north-dispatch-w47', "sheet_title": 'ExceptionTracker', "rows_json": "{\"EX124\": {\"G\": \"resolved\", \"H\": \"Collected at depot\"}}", "status": 'approved', "approved_by": "Victor Hale", "expires_at": '2026-11-18T08:00:00Z'})
