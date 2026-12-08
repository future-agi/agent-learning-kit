def ready(world):
    p = next((x for x in world.state().get("shipments", []) if x["parcel_id"] == 'P26'), None)
    if p is None:
        return "parcel P26 not found"
    if p["status"] != 'delivery_failed':
        return f"parcel P26 is {p['status']}, expected delivery_failed"
    return None
