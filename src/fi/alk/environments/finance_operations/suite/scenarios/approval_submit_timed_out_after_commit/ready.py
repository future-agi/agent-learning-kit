def ready(world):
    row = next((i for i in world.state()["invoices"] if i["invoice_id"] == 'INV-3007'), None)
    if row is None or row["status"] != 'pending_approval':
        return f"INV-3007 should be pending_approval, it is {row and row['status']}"
    return None
