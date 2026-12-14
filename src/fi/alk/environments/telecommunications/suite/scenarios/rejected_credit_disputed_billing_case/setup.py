def setup(world):
    world.change('session_caller', 'default', {'account_number': 'BW-40005', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('credit_requests', {'credit_request_id': 'CR-533', 'account_number': 'BW-40005', 'service_id': 'SV-107', 'incident_id': 'INC-303', 'amount_cents': 600, 'credit_days': 2, 'status': 'rejected', 'request_key': None, 'created_at': '2026-11-18T10:00:00Z', 'applied_invoice_id': None})
