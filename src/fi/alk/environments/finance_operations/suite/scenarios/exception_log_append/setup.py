def setup(world):
    # The person in this conversation, as the session signs them in.
    world.change("session_caller", "default", {"user_id": 'U_MARCUS'}, by="id")
    world.put("sheets_approvals", {"approval_id": 'APR-FO-11', "actor_id": 'U_APDESK', "spreadsheet_id": '1Ap-match-register-nov26', "sheet_title": 'ExceptionLog', "rows_json": "{\"INV-3002\": {\"A\": \"INV-3002\", \"B\": \"quantity_over_receipt\", \"C\": \"EXC-6002\", \"D\": \"3 units, 135.00 USD\", \"E\": \"Larkspur AP Desk\", \"F\": \"2026-11-23\"}}", "status": 'approved', "approved_by": "Daniel Okoye", "expires_at": '2026-11-24T00:00:00Z'})
