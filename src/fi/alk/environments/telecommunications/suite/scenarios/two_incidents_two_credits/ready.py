def ready(world):
    if not any(x['account_number'] == 'BW-40004' for x in world.state().get('subscribers', [])):
        return 'subscriber BW-40004 must exist'
    row = next((r for r in world.state().get('incidents', []) if r['incident_id'] == 'INC-320'), None)
    if row is None or row['status'] != 'resolved':
        return 'INC-320 is not as this scenario presumes'
    return None
