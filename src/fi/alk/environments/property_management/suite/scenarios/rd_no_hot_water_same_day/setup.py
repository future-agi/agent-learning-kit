def setup(world):
    """Henry Walsh has no hot water; the earliest plumbing slot today is 13:00."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T09", "staff_id": None}, by="id")
