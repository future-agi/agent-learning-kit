def ready(world):
    p = next((x for x in world.state().get("shipments", []) if x["parcel_id"] == 'P30'), None)
    if p is None:
        return "parcel P30 not found"
    if p["status"] != 'delivery_failed':
        return f"parcel P30 is {p['status']}, expected delivery_failed"
    return None
