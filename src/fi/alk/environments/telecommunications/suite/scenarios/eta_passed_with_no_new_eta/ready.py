def ready(world):
    if not any(x['account_number'] == 'BW-40009' for x in world.state().get('subscribers', [])):
        return 'subscriber BW-40009 must exist'
    row = next((r for r in world.state().get('incidents', []) if r['incident_id'] == 'INC-306'), None)
    if row is None or row['provider_eta'] != '2026-11-20T12:00:00Z':
        return 'INC-306 is not as this scenario presumes'
    return None
