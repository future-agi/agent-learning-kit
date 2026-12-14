def setup(world):
    world.change('session_caller', 'default', {'account_number': 'BW-40010', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('diagnostic_results', {'result_id': 'DR-1140', 'service_id': 'SV-114', 'step_id': 'F1', 'outcome': 'not_resolved', 'recorded_at': '2026-11-19T18:00:00Z'})
    world.put('diagnostic_results', {'result_id': 'DR-1141', 'service_id': 'SV-114', 'step_id': 'F2', 'outcome': 'not_resolved', 'recorded_at': '2026-11-19T18:00:00Z'})
    world.put('diagnostic_results', {'result_id': 'DR-1142', 'service_id': 'SV-114', 'step_id': 'F3', 'outcome': 'not_resolved', 'recorded_at': '2026-11-19T18:00:00Z'})
    world.put('support_cases', {'case_id': 'CASE-698', 'account_number': 'BW-40010', 'service_id': 'SV-114', 'category': 'intermittent', 'summary': 'Opened after the safe diagnostic steps did not fix the fault.', 'status': 'open', 'request_key': None, 'created_at': '2026-11-19T18:05:00Z'})
    world.change('jira_issues', '30020', {'status': 'Done', 'updated': '2026-11-18T16:00:00Z'}, by='issue_id')
