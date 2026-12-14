def ready(world):
    p = next((x for x in world.state().get("shipments", []) if x["parcel_id"] == 'P27'), None)
    if p is None:
        return "parcel P27 not found"
    if p["status"] != 'delivered':
        return f"parcel P27 is {p['status']}, expected delivered"
    return None
