def setup(world):
    # The person in this conversation, as the session signs them in.
    world.change("session_caller", "default", {"user_id": 'U_MARCUS'}, by="id")
    world.put("invoice_holds", {"hold_id": "HLD-6991", "invoice_id": "INV-3011", "reason": "Packing slip missing from the glove delivery", "previous_status": "received", "placed_by": "U_AISHA", "placed_at": "2026-11-20T10:00:00Z"})
    world.change("invoices", "INV-3011", {"status": "on_hold"}, by="invoice_id")
