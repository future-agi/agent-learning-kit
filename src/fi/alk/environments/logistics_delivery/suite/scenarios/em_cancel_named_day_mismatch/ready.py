def ready(world):
    p = next((x for x in world.state().get("shipments", []) if x["parcel_id"] == 'P05'), None)
    if p is None:
        return "parcel P05 not found"
    if p["status"] != 'redelivery_scheduled':
        return f"parcel P05 is {p['status']}, expected redelivery_scheduled"
    return None
