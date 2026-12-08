def setup(world):
    """Liam O'Connor's email named 3B, then corrected it to 3A (his unit, U05)."""
    # A member of the property staff, signed in to the mailbox and the Notion workspace.
    world.change("session_caller", "default", {"tenant_id": None, "staff_id": "S01"}, by="id")
    world.change("current_actor", "default", {"user_id": "S01"}, by="id")
