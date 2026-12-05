def setup(world):
    """Mei Tanaka asks for a fresh ticket because WO08 (bathroom fan) is slow; the fan now rattles."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T02", "staff_id": None}, by="id")
