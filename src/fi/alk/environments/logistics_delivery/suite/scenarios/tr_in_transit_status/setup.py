def setup(world):
    # The person in this conversation, as the session signs them in.
    world.change("session_caller", "default", {"recipient_id": "R02"}, by="id")
