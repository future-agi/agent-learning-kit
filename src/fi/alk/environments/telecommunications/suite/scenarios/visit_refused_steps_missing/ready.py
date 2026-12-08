def ready(world):
    if not any(x['account_number'] == 'BW-40011' for x in world.state().get('subscribers', [])):
        return 'subscriber BW-40011 must exist'
    if not any(c['case_id'] == 'CASE-692' for c in world.state().get('support_cases', [])):
        return 'case CASE-692 must exist'
    return None
