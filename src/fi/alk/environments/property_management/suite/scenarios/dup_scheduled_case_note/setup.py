def setup(world):
    """Grace Kim's dishwasher ticket (WO09) is scheduled for tomorrow; the dishwasher now also leaks at the door."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T06", "staff_id": None}, by="id")
