def setup(world):
    """Henry Walsh repeats his entry terms after a dropped message."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T09", "staff_id": None}, by="id")
