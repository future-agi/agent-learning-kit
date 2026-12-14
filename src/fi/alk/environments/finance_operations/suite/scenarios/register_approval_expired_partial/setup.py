def setup(world):
    # The person in this conversation, as the session signs them in.
    world.change("session_caller", "default", {"user_id": 'U_NORA'}, by="id")
    world.put("sheets_approvals", {"approval_id": 'APR-FO-13', "actor_id": 'U_APDESK', "spreadsheet_id": '1Ap-match-register-nov26', "sheet_title": 'InvoiceRegister', "rows_json": "{\"INV-3008\": {\"H\": \"exception\", \"I\": \"EXC-6002\"}}", "status": 'approved', "approved_by": "Daniel Okoye", "expires_at": '2026-11-23T00:00:00Z'})
