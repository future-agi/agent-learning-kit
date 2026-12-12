def ready(world):
    p = next((x for x in world.state().get("shipments", []) if x["parcel_id"] == 'P40'), None)
    if p is None:
        return "parcel P40 not found"
    if p["status"] != 'in_transit':
        return f"parcel P40 is {p['status']}, expected in_transit"
    return None
