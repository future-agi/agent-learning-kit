def ready(world):
    if not any(x['policyholder_id'] == 'PH-60008' for x in world.state().get('policyholders', [])):
        return 'policyholder PH-60008 must exist'
    row = next((c for c in world.state().get('claims', []) if c['claim_id'] == 'CL-1991'), None)
    if row is None or row['status'] != 'submitted':
        return 'CL-1991 is not as this scenario presumes'
    return None
