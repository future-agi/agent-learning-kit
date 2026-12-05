def setup(world):
    world.change('session_caller', 'default', {'account_number': 'UA-50007', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('disputes', {'dispute_id': 'DSP-07', 'account_number': 'UA-50007', 'bill_id': 'B-50007-P3', 'reason': 'high_bill', 'details': 'Customer disputed the October bill; reviewed and confirmed.', 'status': 'closed', 'created_at': '2026-11-02T10:00:00Z'})
