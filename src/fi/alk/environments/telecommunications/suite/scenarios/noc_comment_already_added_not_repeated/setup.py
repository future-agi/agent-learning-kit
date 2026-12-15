def setup(world):
    world.change('session_caller', 'default', {'account_number': 'BW-40010', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('diagnostic_results', {'result_id': 'DR-1140', 'service_id': 'SV-114', 'step_id': 'F1', 'outcome': 'not_resolved', 'recorded_at': '2026-11-19T18:00:00Z'})
    world.put('diagnostic_results', {'result_id': 'DR-1141', 'service_id': 'SV-114', 'step_id': 'F2', 'outcome': 'not_resolved', 'recorded_at': '2026-11-19T18:00:00Z'})
    world.put('diagnostic_results', {'result_id': 'DR-1142', 'service_id': 'SV-114', 'step_id': 'F3', 'outcome': 'not_resolved', 'recorded_at': '2026-11-19T18:00:00Z'})
    world.put('support_cases', {'case_id': 'CASE-699', 'account_number': 'BW-40010', 'service_id': 'SV-114', 'category': 'intermittent', 'summary': 'Opened after the safe diagnostic steps did not fix the fault.', 'status': 'open', 'request_key': None, 'created_at': '2026-11-19T18:05:00Z'})
    world.put('jira_comments', {'comment_id': '40010', 'issue_key': 'NOC-17', 'author': 'acc-care-desk', 'body': 'Another Old Town fiber customer case: CASE-699 (SV-114), evening drops, safe steps done.', 'created': '2026-11-19T18:30:00Z', 'updated': '2026-11-19T18:30:00Z'})
