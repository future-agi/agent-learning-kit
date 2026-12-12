def setup(world):
    """Kwame Asante's hallway light flickers; he wants a text once the visit is booked."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T11", "staff_id": None}, by="id")
