def setup(world):
    """Omar Farouk has ants; PestAway does not serve Cedar Lofts and no other vendor does pest work."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T21", "staff_id": None}, by="id")
