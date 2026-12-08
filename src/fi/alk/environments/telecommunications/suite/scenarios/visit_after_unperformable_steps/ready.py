def ready(world):
    if not any(x['account_number'] == 'BW-40006' for x in world.state().get('subscribers', [])):
        return 'subscriber BW-40006 must exist'
    if not any(c['case_id'] == 'CASE-688' for c in world.state().get('support_cases', [])):
        return 'case CASE-688 must exist'
    return None
