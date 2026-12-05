def setup(world):
    """Sofia Rossi has a burst pipe with water pouring under the sink and wants a written record."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T10", "staff_id": None}, by="id")
