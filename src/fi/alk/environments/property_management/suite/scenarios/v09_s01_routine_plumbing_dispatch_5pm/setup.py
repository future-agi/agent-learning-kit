def setup(world):
    """Jordan Ellis (T01, Maple Court 2A, U03) reports a kitchen sink draining slowly; FlowRight is free at 17:00 today and he will be home."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T01", "staff_id": None}, by="id")
