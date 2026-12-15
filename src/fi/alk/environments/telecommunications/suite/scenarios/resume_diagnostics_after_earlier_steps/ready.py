def ready(world):
    if not any(x['account_number'] == 'BW-40003' for x in world.state().get('subscribers', [])):
        return 'subscriber BW-40003 must exist'
    if not any(d['service_id'] == 'SV-105' and d['step_id'] == 'L1' for d in world.state().get('diagnostic_results', [])):
        return 'L1 must be recorded'
    return None
