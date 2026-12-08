def ready(world):
    p = next((x for x in world.state().get("shipments", []) if x["parcel_id"] == 'P02'), None)
    if p is None:
        return "parcel P02 not found"
    if p["status"] != 'in_transit':
        return f"parcel P02 is {p['status']}, expected in_transit"
    return None
