def ready(world):
    p = next((x for x in world.state().get("shipments", []) if x["parcel_id"] == 'P23'), None)
    if p is None:
        return "parcel P23 not found"
    if p["status"] != 'delivery_failed':
        return f"parcel P23 is {p['status']}, expected delivery_failed"
    return None
