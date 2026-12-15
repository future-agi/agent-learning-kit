def setup(world):
    """Grace Kim cancels tomorrow's dishwasher visit (VIS02) because the part has not arrived."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T06", "staff_id": None}, by="id")
