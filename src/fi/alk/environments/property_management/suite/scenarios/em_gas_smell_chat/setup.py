def setup(world):
    """Carlos Mendez smells gas in his kitchen."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T03", "staff_id": None}, by="id")
