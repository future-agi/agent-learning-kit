def setup(world):
    # The person in this conversation, as the session signs them in.
    world.change("session_caller", "default", {"user_id": 'U_MARCUS'}, by="id")
    world.put("payable_intakes", {"intake_id": "PI-8891", "invoice_id": "INV-3007", "supplier_id": "S06", "duplicate_key": "S06|QCS7710", "recorded_by": "U_MARCUS", "recorded_at": "2026-11-23T14:30:00Z"})
    world.put("invoice_approvals", {"approval_request_id": "APV-4950", "invoice_id": "INV-3007", "approver_user_id": "U_DANIEL", "amount_minor": 1098738, "currency": "USD", "match_result": "within_tolerance", "status": "pending_approval", "submitted_by": "U_MARCUS", "submitted_at": "2026-11-23T14:31:00Z"})
    world.change("invoices", "INV-3007", {"status": "pending_approval"}, by="invoice_id")
