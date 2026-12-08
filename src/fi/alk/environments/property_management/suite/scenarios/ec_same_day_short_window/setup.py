def setup(world):
    """Fatima Rahman has a dead bedroom outlet and is home only today 14:30-16:30."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T08", "staff_id": None}, by="id")
