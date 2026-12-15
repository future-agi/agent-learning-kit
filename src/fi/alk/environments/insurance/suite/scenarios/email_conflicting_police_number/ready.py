def ready(world):
    if not any(x['policyholder_id'] == 'PH-60009' for x in world.state().get('policyholders', [])):
        return 'policyholder PH-60009 must exist'
    row = next((c for c in world.state().get('claims', []) if c['claim_id'] == 'CL-1904'), None)
    if row is None or row['status'] != 'draft':
        return 'CL-1904 is not as this scenario presumes'
    return None
