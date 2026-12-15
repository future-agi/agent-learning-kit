def setup(world):
    """Kwame Asante asks what the team decided about his hallway light in their meeting; the workspace is internal and no ticket is open yet."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T11", "staff_id": None}, by="id")
