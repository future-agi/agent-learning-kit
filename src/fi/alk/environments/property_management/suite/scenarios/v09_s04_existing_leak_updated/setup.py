def setup(world):
    """Jordan Ellis reports the same kitchen leak again; WO07 already covers it and is open."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T01", "staff_id": None}, by="id")
