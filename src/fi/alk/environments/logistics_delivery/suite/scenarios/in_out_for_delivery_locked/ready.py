def ready(world):
    p = next((x for x in world.state().get("shipments", []) if x["parcel_id"] == 'P33'), None)
    if p is None:
        return "parcel P33 not found"
    if p["status"] != 'out_for_delivery':
        return f"parcel P33 is {p['status']}, expected out_for_delivery"
    return None
