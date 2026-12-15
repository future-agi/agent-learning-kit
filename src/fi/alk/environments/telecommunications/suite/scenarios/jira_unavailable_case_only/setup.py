def setup(world):
    world.change('session_caller', 'default', {'account_number': 'BW-40015', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('diagnostic_results', {'result_id': 'DR-1190', 'service_id': 'SV-119', 'step_id': 'D1', 'outcome': 'not_resolved', 'recorded_at': '2026-11-20T09:00:00Z'})
    world.put('diagnostic_results', {'result_id': 'DR-1191', 'service_id': 'SV-119', 'step_id': 'D2', 'outcome': 'not_resolved', 'recorded_at': '2026-11-20T09:00:00Z'})
    world.put('diagnostic_results', {'result_id': 'DR-1192', 'service_id': 'SV-119', 'step_id': 'D3', 'outcome': 'not_resolved', 'recorded_at': '2026-11-20T09:00:00Z'})
    world.change('environment_policy', 'jira_service_available', {'value': 'false'}, by='name')
