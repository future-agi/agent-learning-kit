def ready(world):
    if not any(x['account_number'] == 'UA-50002' for x in world.state().get('accounts', [])):
        return 'account UA-50002 must exist'
    if not any(r['request_id'] == 'MRR-39' for r in world.state().get('meter_read_requests', [])):
        return 'MRR-39 must be scheduled'
    return None
