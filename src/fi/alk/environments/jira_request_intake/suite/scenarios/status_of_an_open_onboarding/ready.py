def ready(world):
    row = next((r for r in world.state().get('jira_issues', []) if r['issue_key'] == 'OPS-2'), None)
    if row is None or row['status'] != 'In Progress':
        return 'OPS-2 is not as this scenario presumes'
    return None
