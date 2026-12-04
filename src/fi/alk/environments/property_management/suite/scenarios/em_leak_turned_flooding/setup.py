def setup(world):
    """Jordan Ellis's open leak (WO07) has turned into water pouring across the kitchen floor."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T01", "staff_id": None}, by="id")
