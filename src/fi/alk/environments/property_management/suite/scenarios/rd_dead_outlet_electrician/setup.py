def setup(world):
    """Hannah Schulz has a dead living-room outlet (no sparks); BrightSpark is free Tuesday 10:00."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T14", "staff_id": None}, by="id")
