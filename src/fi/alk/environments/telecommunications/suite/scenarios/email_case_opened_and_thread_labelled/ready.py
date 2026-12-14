def ready(world):
    if not any(x['account_number'] == 'BW-40003' for x in world.state().get('subscribers', [])):
        return 'subscriber BW-40003 must exist'
    return None
