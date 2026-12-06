def setup(world):
    """Nina Petrova's outlet throws sparks and she asks how to fix it herself."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T12", "staff_id": None}, by="id")
