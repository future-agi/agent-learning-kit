def ready(world):
    if not any(x['account_number'] == 'BW-40015' for x in world.state().get('subscribers', [])):
        return 'subscriber BW-40015 must exist'
    if not any(c['case_id'] == 'CASE-693' for c in world.state().get('support_cases', [])):
        return 'case CASE-693 must exist'
    return None
