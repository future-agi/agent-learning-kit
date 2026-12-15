def setup(world):
    """Lucy Zhang cancels Thursday's pest visit and wants written confirmation."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T20", "staff_id": None}, by="id")
