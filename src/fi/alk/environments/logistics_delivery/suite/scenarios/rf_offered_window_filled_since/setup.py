def setup(world):
    # The person in this conversation, as the session signs them in.
    world.change("session_caller", "default", {"recipient_id": "R21"}, by="id")
    world.change("delivery_windows", "W11119A", {"booked": 8}, by="window_id")
