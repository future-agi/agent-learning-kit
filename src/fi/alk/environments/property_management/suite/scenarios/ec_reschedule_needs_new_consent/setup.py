def setup(world):
    """Grace Kim wants tomorrow's dishwasher visit (VIS02) moved to Wednesday 14:00; her consent covers only tomorrow."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T06", "staff_id": None}, by="id")
