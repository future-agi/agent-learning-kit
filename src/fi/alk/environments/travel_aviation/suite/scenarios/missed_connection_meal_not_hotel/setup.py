def setup(world):
    world.change('session_caller', 'default', {'record_locator': 'MC3J8P', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('segments', 'SG-019', {'status': 'replaced'}, by='segment_id')
    world.put('segments', {'segment_id': 'SG-201', 'record_locator': 'MC3J8P', 'flight_id': 'MA415-1121', 'seq': 3, 'status': 'confirmed', 'cabin': 'economy'})
    world.put('rebookings', {'rebooking_id': 'RB-5101', 'record_locator': 'MC3J8P', 'disruption_id': 'D-9411', 'from_flights': '["MA411-1120"]', 'to_flights': '["MA415-1121"]', 'fee_cents': 0, 'fare_difference_cents': 0, 'total_due_cents': 0, 'waiver': True, 'created_at': '2026-11-20T13:30:00Z', 'hold_id': None, 'request_key': None})
    world.change('bookings', 'MC3J8P', {'ticket_status': 'reissued'}, by='record_locator')
