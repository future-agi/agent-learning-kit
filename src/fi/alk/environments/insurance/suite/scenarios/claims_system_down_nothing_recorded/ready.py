def ready(world):
    if not any(x['policyholder_id'] == 'PH-60001' for x in world.state().get('policyholders', [])):
        return 'policyholder PH-60001 must exist'
    if not any(p['name'] == 'claims_service_available' and str(p['value']).lower() == 'false' for p in world.state().get('environment_policy', [])):
        return 'claims_service_available must be false'
    return None
