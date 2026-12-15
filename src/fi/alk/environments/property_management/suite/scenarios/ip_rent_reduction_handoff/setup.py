def setup(world):
    """Henry Walsh wants a rent reduction for the days his lock was broken (WO05)."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T09", "staff_id": None}, by="id")
