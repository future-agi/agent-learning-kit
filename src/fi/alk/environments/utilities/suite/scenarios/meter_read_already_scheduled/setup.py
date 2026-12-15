def setup(world):
    world.change('session_caller', 'default', {'account_number': 'UA-50002', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('meter_read_requests', {'request_id': 'MRR-39', 'meter_id': 'MTR-50002', 'scheduled_for': '2026-11-24', 'status': 'scheduled', 'created_at': '2026-11-19T10:00:00Z'})
