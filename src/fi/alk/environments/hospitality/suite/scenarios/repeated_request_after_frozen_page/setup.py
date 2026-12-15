def setup(world):
    """The base world, with 1 fixture row(s) for this case, and who is in the conversation."""
    world.put('guest_requests', {'request_id': 'GR701', 'reservation_id': 'R05', 'category': 'late_checkout', 'details': 'Late check-out (website)', 'requested_time': '2026-11-15T13:00', 'status': 'requested', 'calendar_event_id': None, 'request_key': 'web-R05-lco', 'created_at': '2026-11-09T14:58:00Z'})
    # The person in this conversation, as the session knows them: the reservations desk, or a
    # guest not yet verified (verify_reservation signs them in).
    world.change("session_caller", "default", {'guest_id': None, 'desk_id': None}, by="id")
