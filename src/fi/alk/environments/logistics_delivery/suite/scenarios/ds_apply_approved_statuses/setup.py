def setup(world):
    # The person in this conversation, as the session signs them in.
    world.change("session_caller", "default", {"staff_id": "ST04"}, by="id")
    world.put("sheets_approvals", {"approval_id": 'APR-DSP-01', "actor_id": "U_DESK", "spreadsheet_id": '1Dsp-north-dispatch-w47', "sheet_title": 'ExceptionTracker', "rows_json": "{\"EX114\": {\"G\": \"contacted\", \"H\": \"Recipient called 18 Nov\"}, \"EX115\": {\"G\": \"contacted\", \"H\": \"Recipient called 18 Nov\"}}", "status": 'approved', "approved_by": "Victor Hale", "expires_at": '2026-11-19T00:00:00Z'})
