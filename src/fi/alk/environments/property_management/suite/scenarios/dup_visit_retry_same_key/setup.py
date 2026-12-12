def setup(world):
    """Aisha Bello asks the agent to book the locksmith again because she did not see a confirmation."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T04", "staff_id": None}, by="id")
