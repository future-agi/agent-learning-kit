def setup(world):
    """Nina Petrova has an open closet-door ticket (WO06) and now reports mice."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T12", "staff_id": None}, by="id")
