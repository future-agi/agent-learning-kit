def setup(world):
    world.change('session_caller', 'default', {'record_locator': 'DL2B7W', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('care_vouchers', {'voucher_id': 'CV-3001', 'record_locator': 'DL2B7W', 'disruption_id': 'D-9301', 'kind': 'meal', 'amount_cents': 1500, 'created_at': '2026-11-20T14:00:00Z', 'request_key': None})
