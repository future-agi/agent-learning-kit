def setup(world):
    """Leah Kim asks the assistant to screen an applicant for vacant 4B."""
    # A member of the property staff, signed in to the mailbox and the Notion workspace.
    world.change("session_caller", "default", {"tenant_id": None, "staff_id": "S04"}, by="id")
    world.change("current_actor", "default", {"user_id": "S04"}, by="id")
