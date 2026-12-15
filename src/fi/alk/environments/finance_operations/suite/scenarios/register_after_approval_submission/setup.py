def setup(world):
    # The person in this conversation, as the session signs them in.
    world.change("session_caller", "default", {"user_id": 'U_OWEN'}, by="id")
    world.put("sheets_approvals", {"approval_id": 'APR-FO-01', "actor_id": 'U_APDESK', "spreadsheet_id": '1Ap-match-register-nov26', "sheet_title": 'InvoiceRegister', "rows_json": "{\"INV-3015\": {\"H\": \"pending_approval\", \"J\": \"APV-5006\"}}", "status": 'approved', "approved_by": "Daniel Okoye", "expires_at": '2026-11-24T00:00:00Z'})
