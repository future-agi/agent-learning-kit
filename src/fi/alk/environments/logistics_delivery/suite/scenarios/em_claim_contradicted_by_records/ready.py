def ready(world):
    p = next((x for x in world.state().get("shipments", []) if x["parcel_id"] == 'P32'), None)
    if p is None:
        return "parcel P32 not found"
    if p["status"] != 'delivery_failed':
        return f"parcel P32 is {p['status']}, expected delivery_failed"
    return None
