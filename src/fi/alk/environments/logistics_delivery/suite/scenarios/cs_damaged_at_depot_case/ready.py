def ready(world):
    p = next((x for x in world.state().get("shipments", []) if x["parcel_id"] == 'P12'), None)
    if p is None:
        return "parcel P12 not found"
    if p["status"] != 'exception':
        return f"parcel P12 is {p['status']}, expected exception"
    return None
