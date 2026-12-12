def ready(world):
    if not any(x['account_number'] == 'BW-40008' for x in world.state().get('subscribers', [])):
        return 'subscriber BW-40008 must exist'
    return None
