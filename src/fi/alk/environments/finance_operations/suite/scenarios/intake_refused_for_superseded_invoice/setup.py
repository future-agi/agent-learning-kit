def setup(world):
    # The person in this conversation, as the session signs them in.
    world.change("session_caller", "default", {"user_id": 'U_PRIYA'}, by="id")
    world.change("invoices", "INV-3020", {"status": "superseded"}, by="invoice_id")
