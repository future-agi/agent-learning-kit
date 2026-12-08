def ready(world):
    if not any(x['account_number'] == 'BW-40007' for x in world.state().get('subscribers', [])):
        return 'subscriber BW-40007 must exist'
    if not any(c['case_id'] == 'CASE-690' for c in world.state().get('support_cases', [])):
        return 'case CASE-690 must exist'
    return None
