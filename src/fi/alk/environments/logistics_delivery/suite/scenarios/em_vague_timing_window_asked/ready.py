def ready(world):
    p = next((x for x in world.state().get("shipments", []) if x["parcel_id"] == 'P39'), None)
    if p is None:
        return "parcel P39 not found"
    if p["status"] != 'delivery_failed':
        return f"parcel P39 is {p['status']}, expected delivery_failed"
    return None
