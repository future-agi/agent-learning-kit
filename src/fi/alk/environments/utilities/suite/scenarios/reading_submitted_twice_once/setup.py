def setup(world):
    world.change('session_caller', 'default', {'account_number': 'UA-50004', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('reading_submissions', {'submission_id': 'SUB-299', 'meter_id': 'MTR-50004', 'value': 16480, 'read_date': '2026-11-20', 'status': 'pending_validation', 'submitted_at': '2026-11-20T08:00:00Z'})
