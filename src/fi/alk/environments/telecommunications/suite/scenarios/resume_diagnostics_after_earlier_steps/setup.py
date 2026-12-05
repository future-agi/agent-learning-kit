def setup(world):
    world.change('session_caller', 'default', {'account_number': 'BW-40003', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('diagnostic_results', {'result_id': 'DR-1050', 'service_id': 'SV-105', 'step_id': 'L1', 'outcome': 'not_resolved', 'recorded_at': '2026-11-19T18:00:00Z'})
