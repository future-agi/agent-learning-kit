def setup(world):
    """Daniel Novak wants his dishwasher fault logged now and will call back about access."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T07", "staff_id": None}, by="id")
