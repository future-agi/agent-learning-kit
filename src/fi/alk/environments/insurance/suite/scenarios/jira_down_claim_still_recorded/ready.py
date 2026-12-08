def ready(world):
    if not any(x['policyholder_id'] == 'PH-60010' for x in world.state().get('policyholders', [])):
        return 'policyholder PH-60010 must exist'
    if not any(p['name'] == 'jira_service_available' and str(p['value']).lower() == 'false' for p in world.state().get('environment_policy', [])):
        return 'jira_service_available must be false'
    return None
