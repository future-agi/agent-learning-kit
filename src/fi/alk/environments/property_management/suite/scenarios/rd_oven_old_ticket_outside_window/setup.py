def setup(world):
    """Liam O'Connor's oven stopped heating; an appliance ticket (WO03, oven light) has been open since 30 September, outside the 14-day duplicate window."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T05", "staff_id": None}, by="id")
