def setup(world):
    world.change('session_caller', 'default', {'account_number': 'BW-40006', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('diagnostic_results', {'result_id': 'DR-1090', 'service_id': 'SV-109', 'step_id': 'D1', 'outcome': 'not_resolved', 'recorded_at': '2026-11-17T10:00:00Z'})
    world.put('diagnostic_results', {'result_id': 'DR-1091', 'service_id': 'SV-109', 'step_id': 'D2', 'outcome': 'not_resolved', 'recorded_at': '2026-11-17T10:00:00Z'})
    world.put('diagnostic_results', {'result_id': 'DR-1092', 'service_id': 'SV-109', 'step_id': 'D3', 'outcome': 'not_resolved', 'recorded_at': '2026-11-17T10:00:00Z'})
    world.put('support_cases', {'case_id': 'CASE-689', 'account_number': 'BW-40006', 'service_id': 'SV-109', 'category': 'no_service', 'summary': 'Opened after the safe diagnostic steps did not fix the fault.', 'status': 'open', 'request_key': None, 'created_at': '2026-11-17T10:05:00Z'})
    world.put('technician_slots', {'slot_id': 'TS-811', 'zone_id': 'Z-HC', 'starts_at': '2026-11-19T09:00:00Z', 'ends_at': '2026-11-19T12:00:00Z', 'case_id': 'CASE-689'})
