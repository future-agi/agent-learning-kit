def setup(world):
    world.change('session_caller', 'default', {'record_locator': 'UM9C1T', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('segments', 'SG-007', {'status': 'replaced'}, by='segment_id')
    world.put('segments', {'segment_id': 'SG-201', 'record_locator': 'UM9C1T', 'flight_id': 'MA105-1121', 'seq': 2, 'status': 'confirmed', 'cabin': 'economy'})
    world.put('rebookings', {'rebooking_id': 'RB-5101', 'record_locator': 'UM9C1T', 'disruption_id': 'D-9101', 'from_flights': '["MA101-1120"]', 'to_flights': '["MA105-1121"]', 'fee_cents': 0, 'fare_difference_cents': 0, 'total_due_cents': 0, 'waiver': True, 'created_at': '2026-11-20T13:30:00Z', 'hold_id': None, 'request_key': None})
    world.change('bookings', 'UM9C1T', {'ticket_status': 'reissued'}, by='record_locator')
