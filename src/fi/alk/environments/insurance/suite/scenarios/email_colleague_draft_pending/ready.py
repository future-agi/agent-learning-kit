def ready(world):
    if not any(x['policyholder_id'] == 'PH-60012' for x in world.state().get('policyholders', [])):
        return 'policyholder PH-60012 must exist'
    if not any(d['id'] == 'd-ivy-1' for d in world.state().get('gmail_drafts', [])):
        return 'the colleague draft must exist'
    return None
