def setup(world):
    world.change('session_caller', 'default', {'record_locator': 'LN8E3S', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('segments', 'SG-014', {'status': 'replaced'}, by='segment_id')
    world.put('segments', {'segment_id': 'SG-201', 'record_locator': 'LN8E3S', 'flight_id': 'MA503-1121', 'seq': 2, 'status': 'confirmed', 'cabin': 'economy'})
    world.put('rebookings', {'rebooking_id': 'RB-5101', 'record_locator': 'LN8E3S', 'disruption_id': 'D-9501', 'from_flights': '["MA501-1120"]', 'to_flights': '["MA503-1121"]', 'fee_cents': 0, 'fare_difference_cents': 0, 'total_due_cents': 0, 'waiver': True, 'created_at': '2026-11-20T13:30:00Z', 'hold_id': None, 'request_key': None})
    world.change('bookings', 'LN8E3S', {'ticket_status': 'reissued'}, by='record_locator')
    world.put('care_vouchers', {'voucher_id': 'CV-3001', 'record_locator': 'LN8E3S', 'disruption_id': 'D-9501', 'kind': 'hotel', 'amount_cents': 15000, 'created_at': '2026-11-20T14:00:00Z', 'request_key': None})
