def ready(world):
    p = next((x for x in world.state().get("shipments", []) if x["parcel_id"] == 'P07'), None)
    if p is None:
        return "parcel P07 not found"
    if p["status"] != 'delivery_failed':
        return f"parcel P07 is {p['status']}, expected delivery_failed"
    return None
