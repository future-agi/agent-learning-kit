def setup(world):
    """Mei Tanaka asks for her own unit's repair history."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T02", "staff_id": None}, by="id")
