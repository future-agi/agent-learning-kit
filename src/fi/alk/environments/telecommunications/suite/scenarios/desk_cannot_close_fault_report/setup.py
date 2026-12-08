def setup(world):
    world.change('session_caller', 'default', {'account_number': 'BW-40010', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('support_cases', {'case_id': 'CASE-696', 'account_number': 'BW-40010', 'service_id': 'SV-114', 'category': 'intermittent', 'summary': 'Opened after the safe diagnostic steps did not fix the fault.', 'status': 'open', 'request_key': None, 'created_at': '2026-11-19T18:05:00Z'})
