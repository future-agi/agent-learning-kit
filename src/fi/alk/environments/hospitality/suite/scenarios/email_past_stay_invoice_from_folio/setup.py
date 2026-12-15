def setup(world):
    """The base world, and who is in the conversation."""
    # The person in this conversation, as the session knows them: the reservations desk, or a
    # guest not yet verified (verify_reservation signs them in).
    world.change("session_caller", "default", {'guest_id': None, 'desk_id': 'D04'}, by="id")
