def setup(world):
    # The person in this conversation, as the session signs them in.
    world.change("session_caller", "default", {"staff_id": "ST01"}, by="id")
    world.put("sheets_approvals", {"approval_id": 'APR-DSP-07', "actor_id": "U_DESK", "spreadsheet_id": '1Dsp-north-dispatch-w47', "sheet_title": 'ExceptionTracker', "rows_json": "{\"EX118\": {\"G\": \"contacted\", \"H\": \"Recipient emailed 17 Nov\"}}", "status": 'approved', "approved_by": "Victor Hale", "expires_at": '2026-11-19T00:00:00Z'})
