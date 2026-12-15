def setup(world):
    """Marcus Reid emailed that he can only be home on weekdays after 3pm."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T15", "staff_id": None}, by="id")
