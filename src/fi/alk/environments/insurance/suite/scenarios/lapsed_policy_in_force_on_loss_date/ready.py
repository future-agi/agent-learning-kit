def ready(world):
    if not any(x['policyholder_id'] == 'PH-60012' for x in world.state().get('policyholders', [])):
        return 'policyholder PH-60012 must exist'
    return None
