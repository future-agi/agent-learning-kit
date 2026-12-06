def setup(world):
    """The base world, with 2 fixture row(s) for this case, and who is in the conversation."""
    world.put('guest_requests', {'request_id': 'GR702', 'reservation_id': 'R09', 'category': 'airport_transfer', 'details': 'Airport drop-off for a day trip', 'requested_time': '2026-11-14T14:30', 'status': 'scheduled', 'calendar_event_id': 'EV-GR702', 'request_key': 'seed-GR702', 'created_at': '2026-11-05T09:00:00Z'})
    world.put('calendar_events', {'event_id': 'EV-GR702', 'calendar_id': 'CAL-P3-SHUTTLE', 'summary': 'Airport transfer - Priya Nair', 'description': 'guest_request:GR702', 'location': 'Meridian Desert Phoenix', 'start_time': '2026-11-14T21:30:00Z', 'end_time': '2026-11-14T22:30:00Z', 'time_zone': 'America/Phoenix', 'status': 'confirmed', 'recurring_event_id': None, 'recurrence_rule': None, 'original_start_time': None, 'version': 1, 'created_at': '2026-11-05T09:00:00Z', 'updated_at': '2026-11-05T09:00:00Z'})
    # The person in this conversation, as the session knows them: the reservations desk, or a
    # guest not yet verified (verify_reservation signs them in).
    world.change("session_caller", "default", {'guest_id': None, 'desk_id': None}, by="id")
