def setup(world):
    """The base world, with 1 fixture row(s) for this case, and who is in the conversation."""
    world.change('room_inventory', 'P2-AQ:2026-11-14', {'rate_cents': 23000, 'rate_version': 2}, by='inv_id')
    # The person in this conversation, as the session knows them: the reservations desk, or a
    # guest not yet verified (verify_reservation signs them in).
    world.change("session_caller", "default", {'guest_id': None, 'desk_id': 'D01'}, by="id")
