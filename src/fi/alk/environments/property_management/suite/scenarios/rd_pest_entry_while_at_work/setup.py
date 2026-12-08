def setup(world):
    """Nina Petrova has mice and will be at work; she allows entry without her on Wednesday 12:00-15:00."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T12", "staff_id": None}, by="id")
