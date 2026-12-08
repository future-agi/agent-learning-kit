def setup(world):
    """Elena Popescu wants FlowRight's 19:00 Tuesday slot for a leaking basin; routine entry ends at 18:00, and 14:00 works for her."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T16", "staff_id": None}, by="id")
