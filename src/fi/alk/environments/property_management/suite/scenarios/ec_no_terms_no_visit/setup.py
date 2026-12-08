def setup(world):
    """Nina Petrova wants her closet door (WO06) fixed 'whenever, while I'm out' but will not give a day or window."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T12", "staff_id": None}, by="id")
