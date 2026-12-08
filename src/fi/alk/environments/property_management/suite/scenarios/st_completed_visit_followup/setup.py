def setup(world):
    """Ravi Iyer asks what happened at last Thursday's BrightSpark visit (VIS04)."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T13", "staff_id": None}, by="id")
