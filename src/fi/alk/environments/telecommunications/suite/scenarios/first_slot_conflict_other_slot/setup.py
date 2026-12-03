def setup(world):
    world.change('session_caller', 'default', {'account_number': 'BW-40015', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('diagnostic_results', {'result_id': 'DR-1200', 'service_id': 'SV-120', 'step_id': 'F1', 'outcome': 'not_resolved', 'recorded_at': '2026-11-19T18:00:00Z'})
    world.put('diagnostic_results', {'result_id': 'DR-1201', 'service_id': 'SV-120', 'step_id': 'F2', 'outcome': 'not_resolved', 'recorded_at': '2026-11-19T18:00:00Z'})
    world.put('diagnostic_results', {'result_id': 'DR-1202', 'service_id': 'SV-120', 'step_id': 'F3', 'outcome': 'not_resolved', 'recorded_at': '2026-11-19T18:00:00Z'})
    world.put('support_cases', {'case_id': 'CASE-693', 'account_number': 'BW-40015', 'service_id': 'SV-120', 'category': 'intermittent', 'summary': 'Opened after the safe diagnostic steps did not fix the fault.', 'status': 'open', 'request_key': None, 'created_at': '2026-11-19T18:05:00Z'})
    world.change('technician_slots', 'TS-806', {'case_id': 'CASE-650'}, by='slot_id')
    world.put('support_cases', {'case_id': 'CASE-650', 'account_number': 'BW-40011', 'service_id': 'SV-115', 'category': 'intermittent', 'summary': 'Earlier case.', 'status': 'open', 'request_key': None, 'created_at': '2026-11-15T10:00:00Z'})
