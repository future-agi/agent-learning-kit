def ready(world):
    if not any(x['account_number'] == 'BW-40010' for x in world.state().get('subscribers', [])):
        return 'subscriber BW-40010 must exist'
    if not any(c['credit_request_id'] == 'CR-531' and c['status'] == 'withdrawn' for c in world.state().get('credit_requests', [])):
        return 'CR-531 must be withdrawn'
    return None
