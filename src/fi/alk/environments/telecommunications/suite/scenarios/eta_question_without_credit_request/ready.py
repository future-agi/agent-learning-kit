def ready(world):
    if not any(x['account_number'] == 'BW-40012' for x in world.state().get('subscribers', [])):
        return 'subscriber BW-40012 must exist'
    return None
