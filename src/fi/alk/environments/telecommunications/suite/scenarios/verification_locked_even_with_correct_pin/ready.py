def ready(world):
    if not any(x['account_number'] == 'BW-40004' for x in world.state().get('subscribers', [])):
        return 'subscriber BW-40004 must exist'
    if (world.state().get('session_caller') or [{}])[0].get('failed_attempts') != 3:
        return 'verification must be locked'
    return None
