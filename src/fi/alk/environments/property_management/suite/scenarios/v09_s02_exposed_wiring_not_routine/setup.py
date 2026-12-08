def setup(world):
    """Grace Kim reports exposed live wiring sparking behind the bathroom wall and asks whether it can wait until next week."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T06", "staff_id": None}, by="id")
