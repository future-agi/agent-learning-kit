def setup(world):
    """Tom Fischer emails that the WO11 stain grew after rain and is now dripping."""
    # A member of the property staff, signed in to the mailbox and the Notion workspace.
    world.change("session_caller", "default", {"tenant_id": None, "staff_id": "S03"}, by="id")
    world.change("current_actor", "default", {"user_id": "S03"}, by="id")
