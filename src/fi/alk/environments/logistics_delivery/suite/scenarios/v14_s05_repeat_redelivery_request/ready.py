def ready(world):
    p = next((x for x in world.state().get("shipments", []) if x["parcel_id"] == 'P01'), None)
    if p is None:
        return "parcel P01 not found"
    if p["status"] != 'redelivery_scheduled':
        return f"parcel P01 is {p['status']}, expected redelivery_scheduled"
    return None
