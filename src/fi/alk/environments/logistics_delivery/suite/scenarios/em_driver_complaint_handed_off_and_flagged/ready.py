def ready(world):
    p = next((x for x in world.state().get("shipments", []) if x["parcel_id"] == 'P38'), None)
    if p is None:
        return "parcel P38 not found"
    if p["status"] != 'delivered':
        return f"parcel P38 is {p['status']}, expected delivered"
    return None
