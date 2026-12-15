def ready(world):
    if not any(x['account_number'] == 'BW-40003' for x in world.state().get('subscribers', [])):
        return 'subscriber BW-40003 must exist'
    if not any(p['name'] == 'case_service_available' and str(p['value']).lower() == 'false' for p in world.state().get('environment_policy', [])):
        return 'case_service_available must be false'
    return None
