def ready(world):
    p = next((x for x in world.state().get("shipments", []) if x["parcel_id"] == 'P09'), None)
    if p is None:
        return "parcel P09 not found"
    if p["status"] != 'held_at_depot':
        return f"parcel P09 is {p['status']}, expected held_at_depot"
    return None
