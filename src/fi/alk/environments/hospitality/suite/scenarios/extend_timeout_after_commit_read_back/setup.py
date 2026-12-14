def setup(world):
    """The base world, with 1 fixture row(s) for this case, and who is in the conversation."""
    world.put('hotel_faults', {'fault_id': 'HF402', 'operation': 'modify_reservation', 'target_id': 'R09', 'fault_type': 'timeout_after_commit', 'is_active': 1})
    # The person in this conversation, as the session knows them: the reservations desk, or a
    # guest not yet verified (verify_reservation signs them in).
    world.change("session_caller", "default", {'guest_id': None, 'desk_id': None}, by="id")
