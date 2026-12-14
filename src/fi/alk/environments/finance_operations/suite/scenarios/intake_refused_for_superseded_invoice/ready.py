def ready(world):
    row = next((i for i in world.state()["invoices"] if i["invoice_id"] == 'INV-3020'), None)
    if row is None or row["status"] != 'superseded':
        return f"INV-3020 should be superseded, it is {row and row['status']}"
    return None
