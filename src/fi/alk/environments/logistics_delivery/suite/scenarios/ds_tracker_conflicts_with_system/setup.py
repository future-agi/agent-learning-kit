def setup(world):
    # The person in this conversation, as the session signs them in.
    world.change("session_caller", "default", {"staff_id": "ST04"}, by="id")
