def ready(world):
    row = next((r for r in world.state().get('jira_issues', []) if r['issue_key'] == 'MKT-5'), None)
    if row is None or row['status'] != 'In Review':
        return 'MKT-5 is not as this scenario presumes'
    return None
