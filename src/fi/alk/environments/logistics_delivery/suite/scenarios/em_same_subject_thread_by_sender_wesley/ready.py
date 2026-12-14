def ready(world):
    p = next((x for x in world.state().get("shipments", []) if x["parcel_id"] == 'P25'), None)
    if p is None:
        return "parcel P25 not found"
    if p["status"] != 'delivery_failed':
        return f"parcel P25 is {p['status']}, expected delivery_failed"
    return None
