def setup(world):
    """Sofia Rossi's first email offered Tuesday after 2pm, her second Wednesday after 3pm."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T10", "staff_id": None}, by="id")
