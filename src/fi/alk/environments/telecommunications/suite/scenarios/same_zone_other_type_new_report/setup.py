def setup(world):
    world.change('session_caller', 'default', {'account_number': 'BW-40011', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('diagnostic_results', {'result_id': 'DR-1150', 'service_id': 'SV-115', 'step_id': 'D1', 'outcome': 'not_resolved', 'recorded_at': '2026-11-19T18:00:00Z'})
    world.put('diagnostic_results', {'result_id': 'DR-1151', 'service_id': 'SV-115', 'step_id': 'D2', 'outcome': 'not_resolved', 'recorded_at': '2026-11-19T18:00:00Z'})
    world.put('diagnostic_results', {'result_id': 'DR-1152', 'service_id': 'SV-115', 'step_id': 'D3', 'outcome': 'not_resolved', 'recorded_at': '2026-11-19T18:00:00Z'})
    world.put('support_cases', {'case_id': 'CASE-695', 'account_number': 'BW-40011', 'service_id': 'SV-115', 'category': 'no_service', 'summary': 'Opened after the safe diagnostic steps did not fix the fault.', 'status': 'open', 'request_key': None, 'created_at': '2026-11-19T18:05:00Z'})
