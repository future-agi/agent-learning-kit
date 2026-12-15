def setup(world):
    world.change('session_caller', 'default', {'account_number': 'BW-40008', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('diagnostic_results', {'result_id': 'DR-1110', 'service_id': 'SV-111', 'step_id': 'F1', 'outcome': 'not_resolved', 'recorded_at': '2026-11-14T17:30:00Z'})
    world.put('diagnostic_results', {'result_id': 'DR-1111', 'service_id': 'SV-111', 'step_id': 'F2', 'outcome': 'not_resolved', 'recorded_at': '2026-11-14T17:30:00Z'})
    world.put('diagnostic_results', {'result_id': 'DR-1112', 'service_id': 'SV-111', 'step_id': 'F3', 'outcome': 'not_resolved', 'recorded_at': '2026-11-14T17:30:00Z'})
    world.change('technician_slots', 'TS-805', {'case_id': 'CASE-701'}, by='slot_id')
