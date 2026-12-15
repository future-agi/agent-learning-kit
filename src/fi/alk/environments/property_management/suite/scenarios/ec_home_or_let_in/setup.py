def setup(world):
    """Chloe Martin will probably be home but allows entry without her if she steps out."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T24", "staff_id": None}, by="id")
