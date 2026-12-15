def setup(world):
    # The person in this conversation, as the session signs them in.
    world.change("session_caller", "default", {"staff_id": "ST04"}, by="id")
    world.put("sheets_approvals", {"approval_id": 'APR-DSP-04', "actor_id": "U_DESK", "spreadsheet_id": '1Dsp-north-dispatch-w47', "sheet_title": 'ExceptionTracker', "rows_json": "{\"EX104\": {\"G\": \"pickup_offered\", \"H\": \"Attempts exhausted; pickup offered\"}}", "status": 'approved', "approved_by": "Victor Hale", "expires_at": '2026-11-19T00:00:00Z'})
