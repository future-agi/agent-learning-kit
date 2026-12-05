def setup(world):
    world.change('session_caller', 'default', {'account_number': 'BW-40015', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('diagnostic_results', {'result_id': 'DR-1190', 'service_id': 'SV-119', 'step_id': 'D1', 'outcome': 'not_resolved', 'recorded_at': '2026-11-20T09:00:00Z'})
    world.put('diagnostic_results', {'result_id': 'DR-1191', 'service_id': 'SV-119', 'step_id': 'D2', 'outcome': 'not_resolved', 'recorded_at': '2026-11-20T09:00:00Z'})
    world.put('diagnostic_results', {'result_id': 'DR-1192', 'service_id': 'SV-119', 'step_id': 'D3', 'outcome': 'not_resolved', 'recorded_at': '2026-11-20T09:00:00Z'})
    world.put('support_cases', {'case_id': 'CASE-697', 'account_number': 'BW-40015', 'service_id': 'SV-119', 'category': 'equipment', 'summary': 'Modem shows no lights after the safe steps.', 'status': 'open', 'request_key': None, 'created_at': '2026-11-20T09:10:00Z'})
