def setup(world):
    """Omar Farouk emailed that the heat has been off since last night (58F inside)."""
    # A member of the property staff, signed in to the mailbox and the Notion workspace.
    world.change("session_caller", "default", {"tenant_id": None, "staff_id": "S03"}, by="id")
    world.change("current_actor", "default", {"user_id": "S03"}, by="id")
