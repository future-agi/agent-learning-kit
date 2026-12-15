def ready(world):
    if not any(x['account_number'] == 'BW-40010' for x in world.state().get('subscribers', [])):
        return 'subscriber BW-40010 must exist'
    if not any(c['case_id'] == 'CASE-696' for c in world.state().get('support_cases', [])):
        return 'case CASE-696 must exist'
    return None
