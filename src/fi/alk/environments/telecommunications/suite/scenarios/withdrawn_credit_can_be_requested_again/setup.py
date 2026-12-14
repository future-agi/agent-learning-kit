def setup(world):
    world.change('session_caller', 'default', {'account_number': 'BW-40010', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('credit_requests', {'credit_request_id': 'CR-531', 'account_number': 'BW-40010', 'service_id': 'SV-114', 'incident_id': 'INC-307', 'amount_cents': 3000, 'credit_days': 19, 'status': 'withdrawn', 'request_key': None, 'created_at': '2026-11-12T10:00:00Z', 'applied_invoice_id': None})
