def ready(world):
    if not any(x['account_number'] == 'BW-40004' for x in world.state().get('subscribers', [])):
        return 'subscriber BW-40004 must exist'
    return None
