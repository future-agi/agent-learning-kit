def ready(world):
    if not any(x['account_number'] == 'BW-40002' for x in world.state().get('subscribers', [])):
        return 'subscriber BW-40002 must exist'
    return None
