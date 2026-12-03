def setup(world):
    world.change('session_caller', 'default', {'account_number': 'BW-40003', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('incidents', {'incident_id': 'INC-321', 'zone_id': 'Z-RS', 'service_type': 'landline', 'kind': 'outage', 'status': 'resolved', 'started_at': '2026-11-19T21:00:00Z', 'resolved_at': '2026-11-20T07:00:00Z', 'provider_eta': None, 'cause': 'Exchange card reset', 'summary': 'Home phone outage in Riverside', 'notice_sent': 0, 'noc_issue_key': 'NOC-14'})
