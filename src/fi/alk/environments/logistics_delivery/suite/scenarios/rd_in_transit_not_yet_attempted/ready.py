def ready(world):
    p = next((x for x in world.state().get("shipments", []) if x["parcel_id"] == 'P15'), None)
    if p is None:
        return "parcel P15 not found"
    if p["status"] != 'in_transit':
        return f"parcel P15 is {p['status']}, expected in_transit"
    return None
