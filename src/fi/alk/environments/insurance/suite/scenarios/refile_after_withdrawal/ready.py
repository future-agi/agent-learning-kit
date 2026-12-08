def ready(world):
    if not any(x['policyholder_id'] == 'PH-60014' for x in world.state().get('policyholders', [])):
        return 'policyholder PH-60014 must exist'
    row = next((c for c in world.state().get('claims', []) if c['claim_id'] == 'CL-1993'), None)
    if row is None or row['status'] != 'withdrawn':
        return 'CL-1993 is not as this scenario presumes'
    return None
