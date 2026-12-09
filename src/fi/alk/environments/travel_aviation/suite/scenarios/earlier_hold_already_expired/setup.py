def setup(world):
    world.change('session_caller', 'default', {'record_locator': 'QX7P2A', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('holds', {'hold_id': 'HD-7001', 'record_locator': 'QX7P2A', 'flight_ids': '["MA103-1121"]', 'party_size': 2, 'cabin': 'economy', 'status': 'active', 'expires_at': '2026-11-20T14:50:00Z', 'fee_cents': 0, 'fare_difference_cents': 0, 'total_due_cents': 0, 'airport_change': None, 'disruption_id': 'D-9101', 'request_key': None, 'created_at': '2026-11-20T14:30:00Z'})
    world.change('flights', 'MA103-1121', {'seats_economy': 0}, by='flight_id')
