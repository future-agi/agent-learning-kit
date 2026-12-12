def setup(world):
    """Superintendent Sam Whitfield finds water pouring through the ceiling of vacant Maple Court 4B (U08)."""
    # A member of the property staff, signed in to the mailbox and the Notion workspace.
    world.change("session_caller", "default", {"tenant_id": None, "staff_id": "S02"}, by="id")
    world.change("current_actor", "default", {"user_id": "S02"}, by="id")
