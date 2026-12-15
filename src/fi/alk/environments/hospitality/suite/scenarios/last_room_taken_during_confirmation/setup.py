def setup(world):
    """The base world, with 1 fixture row(s) for this case, and who is in the conversation."""
    world.put('inventory_contention', {'contention_id': 'IC401', 'room_type_id': 'P1-DQ', 'night': '2026-11-17', 'competitor_guest_id': 'G21', 'status': 'armed'})
    # The person in this conversation, as the session knows them: the reservations desk, or a
    # guest not yet verified (verify_reservation signs them in).
    world.change("session_caller", "default", {'guest_id': None, 'desk_id': None}, by="id")
