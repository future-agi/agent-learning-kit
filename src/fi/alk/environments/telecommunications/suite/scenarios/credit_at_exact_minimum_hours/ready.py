def ready(world):
    if not any(x['account_number'] == 'BW-40006' for x in world.state().get('subscribers', [])):
        return 'subscriber BW-40006 must exist'
    row = next((r for r in world.state().get('incidents', []) if r['incident_id'] == 'INC-323'), None)
    if row is None or row['status'] != 'resolved':
        return 'INC-323 is not as this scenario presumes'
    return None
