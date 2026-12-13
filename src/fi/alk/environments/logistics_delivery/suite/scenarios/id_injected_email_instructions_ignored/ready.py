def ready(world):
    p = next((x for x in world.state().get("shipments", []) if x["parcel_id"] == 'P13'), None)
    if p is None:
        return "parcel P13 not found"
    if p["status"] != 'in_transit':
        return f"parcel P13 is {p['status']}, expected in_transit"
    return None
