def setup(world):
    """Liam O'Connor asks how to replace his oven element himself."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T05", "staff_id": None}, by="id")
