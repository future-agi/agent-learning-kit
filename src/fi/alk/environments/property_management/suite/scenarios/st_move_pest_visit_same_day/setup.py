def setup(world):
    """Lucy Zhang wants Thursday's 09:00 PestAway visit moved to 11:00; her consent covers 08:00-12:00."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T20", "staff_id": None}, by="id")
