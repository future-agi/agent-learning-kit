def setup(world):
    """Sam Osei asks to re-import the December 2025 meeting's action; the page is in the trash."""
    # A member of the property staff, signed in to the mailbox and the Notion workspace.
    world.change("session_caller", "default", {"tenant_id": None, "staff_id": "S03"}, by="id")
    world.change("current_actor", "default", {"user_id": "S03"}, by="id")
