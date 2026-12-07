def ready(world):
    if not any(x['account_number'] == 'BW-40005' for x in world.state().get('subscribers', [])):
        return 'subscriber BW-40005 must exist'
    if not any(r['credit_request_id'] == 'CR-533' for r in world.state().get('credit_requests', [])):
        return 'CR-533 must exist'
    return None
