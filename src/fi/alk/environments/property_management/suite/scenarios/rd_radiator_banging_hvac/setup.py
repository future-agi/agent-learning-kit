def setup(world):
    """Ben Carter's radiator clanks at night; CoolAir is free Wednesday 13:00."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T19", "staff_id": None}, by="id")
