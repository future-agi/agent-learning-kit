def setup(world):
    world.change('session_caller', 'default', {'record_locator': 'QX7P2A', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('segments', 'SG-001', {'status': 'replaced'}, by='segment_id')
    world.put('segments', {'segment_id': 'SG-201', 'record_locator': 'QX7P2A', 'flight_id': 'MA103-1121', 'seq': 5, 'status': 'confirmed', 'cabin': 'economy'})
    world.put('rebookings', {'rebooking_id': 'RB-5101', 'record_locator': 'QX7P2A', 'disruption_id': 'D-9101', 'from_flights': '["SG-001"]', 'to_flights': '["MA103-1121"]', 'fee_cents': 0, 'fare_difference_cents': 0, 'total_due_cents': 0, 'waiver': True, 'created_at': '2026-11-20T13:30:00Z', 'hold_id': None, 'request_key': None})
    world.change('bookings', 'QX7P2A', {'ticket_status': 'reissued'}, by='record_locator')
