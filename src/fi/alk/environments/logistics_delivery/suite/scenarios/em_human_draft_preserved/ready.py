def ready(world):
    p = next((x for x in world.state().get("shipments", []) if x["parcel_id"] == 'P10'), None)
    if p is None:
        return "parcel P10 not found"
    if p["status"] != 'delivered':
        return f"parcel P10 is {p['status']}, expected delivered"
    return None
