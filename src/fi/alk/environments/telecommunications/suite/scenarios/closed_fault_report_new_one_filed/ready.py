def ready(world):
    if not any(x['account_number'] == 'BW-40010' for x in world.state().get('subscribers', [])):
        return 'subscriber BW-40010 must exist'
    if not any(c['case_id'] == 'CASE-698' for c in world.state().get('support_cases', [])):
        return 'case CASE-698 must exist'
    if not any(j['issue_key'] == 'NOC-17' and j['status'] == 'Done' for j in world.state().get('jira_issues', [])):
        return 'NOC-17 must be Done'
    return None
