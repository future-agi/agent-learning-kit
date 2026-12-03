def setup(world):
    world.change('session_caller', 'default', {'account_number': 'BW-40004', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('incidents', {'incident_id': 'INC-320', 'zone_id': 'Z-NF', 'service_type': 'broadband_fiber', 'kind': 'outage', 'status': 'resolved', 'started_at': '2026-10-24T09:00:00Z', 'resolved_at': '2026-10-25T13:00:00Z', 'provider_eta': None, 'cause': 'Fibre damaged by a delivery truck', 'summary': 'Fiber outage in Northfield', 'notice_sent': 0, 'noc_issue_key': 'NOC-16'})
