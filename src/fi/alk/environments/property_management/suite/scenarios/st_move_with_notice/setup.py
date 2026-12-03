def setup(world):
    """Lucy Zhang moves Thursday's visit to 11:00 and wants the new time sent to her."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T20", "staff_id": None}, by="id")
