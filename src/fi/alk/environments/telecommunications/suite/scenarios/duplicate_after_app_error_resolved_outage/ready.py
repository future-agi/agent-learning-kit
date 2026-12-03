def ready(world):
    if not any(x['account_number'] == 'BW-40005' for x in world.state().get('subscribers', [])):
        return 'subscriber BW-40005 must exist'
    if not any(c['credit_request_id'] == 'CR-530' for c in world.state().get('credit_requests', [])):
        return 'CR-530 must exist'
    return None
