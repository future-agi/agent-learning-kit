def setup(world):
    """Fatima Rahman asks when PestAway comes."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T08", "staff_id": None}, by="id")
