def setup(world):
    """Mei Tanaka's mildew returned; the earlier mold ticket (WO12) is completed."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T02", "staff_id": None}, by="id")
