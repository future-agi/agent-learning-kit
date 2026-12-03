def setup(world):
    world.change('session_caller', 'default', {'account_number': 'BW-40005', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('credit_requests', {'credit_request_id': 'CR-530', 'account_number': 'BW-40005', 'service_id': 'SV-107', 'incident_id': 'INC-303', 'amount_cents': 600, 'credit_days': 2, 'status': 'pending_review', 'request_key': 'app-40005-1', 'created_at': '2026-11-20T09:12:00Z', 'applied_invoice_id': None})
