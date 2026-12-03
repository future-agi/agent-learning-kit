def setup(world):
    # The person in this conversation, as the session signs them in.
    world.change("session_caller", "default", {"user_id": 'U_MARCUS'}, by="id")
    world.put("payable_intakes", {"intake_id": "PI-8890", "invoice_id": "INV-3032", "supplier_id": "S01", "duplicate_key": "S01|BL24101", "recorded_by": "U_MARCUS", "recorded_at": "2026-11-23T14:20:00Z"})
    world.change("invoices", "INV-3032", {"status": "intake_recorded"}, by="invoice_id")
