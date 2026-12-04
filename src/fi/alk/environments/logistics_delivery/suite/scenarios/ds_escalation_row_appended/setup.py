def setup(world):
    # The person in this conversation, as the session signs them in.
    world.change("session_caller", "default", {"staff_id": "ST01"}, by="id")
    world.put("sheets_approvals", {"approval_id": 'APR-DSP-05', "actor_id": "U_DESK", "spreadsheet_id": '1Dsp-north-dispatch-w47', "sheet_title": 'Escalations', "rows_json": "{\"EX119\": {\"A\": \"EX119\", \"B\": \"P30\", \"C\": \"high_value_signature\", \"D\": \"Watch worth $1,200; second attempt needs supervisor\", \"E\": \"Nadia Brooks\", \"F\": \"2026-11-18\"}}", "status": 'approved', "approved_by": "Victor Hale", "expires_at": '2026-11-19T00:00:00Z'})
