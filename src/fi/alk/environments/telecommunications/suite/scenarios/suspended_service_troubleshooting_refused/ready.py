def ready(world):
    if not any(x['account_number'] == 'BW-40013' for x in world.state().get('subscribers', [])):
        return 'subscriber BW-40013 must exist'
    return None
