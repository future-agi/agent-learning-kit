def setup(world):
    """Jordan Ellis asks for his slow drain to be logged and for one to be opened for 2B too."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T01", "staff_id": None}, by="id")
