def setup(world):
    """Diego Alvarez has mildew in the bathroom and allows entry without him Thursday 12:00-16:00."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T23", "staff_id": None}, by="id")
