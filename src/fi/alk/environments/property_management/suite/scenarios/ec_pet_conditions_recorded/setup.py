def setup(world):
    """Lucy Zhang has a slow kitchen drain and allows entry without her Wednesday 9-12 with a cat condition."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T20", "staff_id": None}, by="id")
