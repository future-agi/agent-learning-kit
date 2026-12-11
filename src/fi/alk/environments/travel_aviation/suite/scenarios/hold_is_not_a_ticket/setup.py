def setup(world):
    world.change('session_caller', 'default', {'record_locator': 'RT4M9K', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('holds', {'hold_id': 'HD-7001', 'record_locator': 'RT4M9K', 'flight_ids': '["MA111-1122"]', 'party_size': 2, 'cabin': 'economy', 'status': 'active', 'expires_at': '2026-11-20T15:15:00Z', 'fee_cents': 0, 'fare_difference_cents': 0, 'total_due_cents': 0, 'airport_change': None, 'disruption_id': 'D-9101', 'request_key': None, 'created_at': '2026-11-20T14:55:00Z'})
    world.change('flights', 'MA111-1122', {'seats_economy': 10}, by='flight_id')
