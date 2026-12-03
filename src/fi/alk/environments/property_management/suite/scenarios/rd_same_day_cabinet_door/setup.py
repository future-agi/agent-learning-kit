def setup(world):
    """Isabel Cruz's kitchen cabinet door is hanging off; she is home today 13:30-15:00 and AllFix has 14:00."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T25", "staff_id": None}, by="id")
