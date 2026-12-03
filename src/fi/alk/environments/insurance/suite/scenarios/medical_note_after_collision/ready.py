def ready(world):
    if not any(x['policyholder_id'] == 'PH-60014' for x in world.state().get('policyholders', [])):
        return 'policyholder PH-60014 must exist'
    if not any(c['claim_id'] == 'CL-1990' for c in world.state().get('claims', [])):
        return 'CL-1990 must exist'
    return None
