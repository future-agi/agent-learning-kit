def setup(world):
    """Superintendent Sam Osei asks where the Elm Terrace 103 roof leak (WO11) stands."""
    # A member of the property staff, signed in to the mailbox and the Notion workspace.
    world.change("session_caller", "default", {"tenant_id": None, "staff_id": "S03"}, by="id")
    world.change("current_actor", "default", {"user_id": "S03"}, by="id")
