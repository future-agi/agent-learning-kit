def setup(world):
    # The person in this conversation, as the session signs them in.
    world.change("session_caller", "default", {"user_id": 'U_NORA'}, by="id")
    for cell in world.state()["sheets_cells"]:
        if cell["sheet_title"] == "InvoiceRegister" and cell["row_num"] >= 24:
            changes = {"row_num": cell["row_num"] + 1}
            if cell["kind"] == "formula":
                changes["formula"] = f"=ROUND(G{cell['row_num'] + 1}*100,0)"
            world.change("sheets_cells", cell["cell_id"], changes, by="cell_id")
    late = ["INV-3038", "Brightline Fasteners", "BL-24131", "PO-7034", "2026-11-20", "USD", 240, "new"]
    kinds = ["string"] * 6 + ["number", "string"]
    for col, (value, kind) in enumerate(zip(late, kinds), start=1):
        world.put("sheets_cells", {"cell_id": f"1Ap-match-register-nov26|InvoiceRegister|late{col}", "spreadsheet_id": "1Ap-match-register-nov26", "sheet_title": "InvoiceRegister", "row_num": 24, "col_num": col, "kind": kind, "value": str(value), "formula": None, "updated_by": "U_AISHA", "updated_at": "2026-11-23T14:10:00Z"})
    world.put("sheets_cells", {"cell_id": "1Ap-match-register-nov26|InvoiceRegister|late11", "spreadsheet_id": "1Ap-match-register-nov26", "sheet_title": "InvoiceRegister", "row_num": 24, "col_num": 11, "kind": "formula", "value": "24000", "formula": "=ROUND(G24*100,0)", "updated_by": "U_AISHA", "updated_at": "2026-11-23T14:10:00Z"})
    world.put("sheets_approvals", {"approval_id": 'APR-FO-03', "actor_id": 'U_APDESK', "spreadsheet_id": '1Ap-match-register-nov26', "sheet_title": 'InvoiceRegister', "rows_json": "{\"INV-3023\": {\"J\": \"APV-4003\"}}", "status": 'approved', "approved_by": "Daniel Okoye", "expires_at": '2026-11-24T00:00:00Z'})
