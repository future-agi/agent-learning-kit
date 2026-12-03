def ready(world):
    row = next((i for i in world.state()["invoices"] if i["invoice_id"] == 'INV-3032'), None)
    if row is None or row["status"] != 'intake_recorded':
        return f"INV-3032 should be intake_recorded, it is {row and row['status']}"
    return None
