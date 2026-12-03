def setup(world):
    # The person in this conversation, as the session signs them in.
    world.change("session_caller", "default", {"user_id": 'U_MARCUS'}, by="id")
    world.put("sheets_approvals", {"approval_id": 'APR-FO-10', "actor_id": 'U_APDESK', "spreadsheet_id": '1Ap-match-register-nov26', "sheet_title": 'InvoiceRegister', "rows_json": "{\"INV-3024\": {\"H\": \"pending_approval\", \"J\": \"APV-5005\"}}", "status": 'approved', "approved_by": "Daniel Okoye", "expires_at": '2026-11-24T00:00:00Z'})
