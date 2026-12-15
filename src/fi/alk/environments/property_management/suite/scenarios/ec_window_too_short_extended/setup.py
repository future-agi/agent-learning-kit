def setup(world):
    """Isabel Cruz's kitchen cabinet door hangs off; she first offers today 13:30-14:15, which cannot hold an hour's visit, then extends to 13:00-15:00 and AllFix comes at 14:00."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T25", "staff_id": None}, by="id")
