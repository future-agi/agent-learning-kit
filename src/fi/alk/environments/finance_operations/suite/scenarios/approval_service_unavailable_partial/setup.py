def setup(world):
    # The person in this conversation, as the session signs them in.
    world.change("session_caller", "default", {"user_id": 'U_MARCUS'}, by="id")
    world.change("environment_policy", "approval_service", {"value": '"unavailable"'}, by="name")
