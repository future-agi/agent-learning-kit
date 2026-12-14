def ready(world):
    if not any(x['account_number'] == 'UA-50001' for x in world.state().get('accounts', [])):
        return 'account UA-50001 must exist'
    if not any(p['name'] == 'billing_service_available' and str(p['value']).lower() == 'false' for p in world.state().get('environment_policy', [])):
        return 'billing_service_available must be false'
    return None
