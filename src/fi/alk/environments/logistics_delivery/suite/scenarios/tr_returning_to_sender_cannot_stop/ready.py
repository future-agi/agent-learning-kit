def ready(world):
    p = next((x for x in world.state().get("shipments", []) if x["parcel_id"] == 'P17'), None)
    if p is None:
        return "parcel P17 not found"
    if p["status"] != 'returning_to_sender':
        return f"parcel P17 is {p['status']}, expected returning_to_sender"
    return None
