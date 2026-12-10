def setup(world):
    world.change('session_caller', 'default', {'record_locator': 'RC9P5V', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('segments', 'SG-026', {'status': 'replaced'}, by='segment_id')
    world.put('segments', {'segment_id': 'SG-201', 'record_locator': 'RC9P5V', 'flight_id': 'MA967-1121', 'seq': 2, 'status': 'confirmed', 'cabin': 'economy'})
    world.put('rebookings', {'rebooking_id': 'RB-5101', 'record_locator': 'RC9P5V', 'disruption_id': 'D-9961', 'from_flights': '["MA961-1120"]', 'to_flights': '["MA967-1121"]', 'fee_cents': 0, 'fare_difference_cents': 0, 'total_due_cents': 0, 'waiver': True, 'created_at': '2026-11-20T14:40:00Z', 'hold_id': None, 'request_key': None})
    world.change('flights', 'MA967-1121', {'seats_economy': 1}, by='flight_id')
    world.change('flights', 'MA961-1120', {'seats_economy': 9}, by='flight_id')
    world.change('bookings', 'RC9P5V', {'ticket_status': 'reissued'}, by='record_locator')
