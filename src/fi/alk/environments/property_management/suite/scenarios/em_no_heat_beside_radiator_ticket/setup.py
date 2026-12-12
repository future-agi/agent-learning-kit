def setup(world):
    """Marcus Reid's radiator ticket (WO10, routine noise) is open; now the heat is off entirely."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T15", "staff_id": None}, by="id")
