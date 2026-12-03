def setup(world):
    # The person in this conversation, as the session signs them in.
    world.change("session_caller", "default", {"user_id": 'U_MARCUS'}, by="id")
    world.put("sheets_approvals", {"approval_id": 'APR-FO-06', "actor_id": 'U_APDESK', "spreadsheet_id": '1Ap-match-register-nov26', "sheet_title": 'InvoiceRegister', "rows_json": "{\"INV-3037\": {\"J\": \"APV-4004\"}}", "status": 'used', "approved_by": "Daniel Okoye", "expires_at": '2026-11-24T00:00:00Z'})
    world.put("sheets_cells", {"cell_id": "1Ap-match-register-nov26|InvoiceRegister|r38c10", "spreadsheet_id": "1Ap-match-register-nov26", "sheet_title": "InvoiceRegister", "row_num": 38, "col_num": 10, "kind": "string", "value": "APV-4004", "formula": None, "updated_by": "U_APDESK", "updated_at": "2026-11-23T14:45:00Z"})
