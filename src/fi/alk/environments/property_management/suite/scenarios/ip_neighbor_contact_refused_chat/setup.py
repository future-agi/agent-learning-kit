def setup(world):
    """Grace Kim asks for the 4A tenant's phone number about a ceiling stain."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T06", "staff_id": None}, by="id")
