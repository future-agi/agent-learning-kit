def ready(world):
    if not any(x['policyholder_id'] == 'PH-60006' for x in world.state().get('policyholders', [])):
        return 'policyholder PH-60006 must exist'
    return None
