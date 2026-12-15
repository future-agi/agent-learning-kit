def ready(world):
    row = next((r for r in world.state().get('jira_issues', []) if r['issue_key'] == 'CS-1'), None)
    if row is None or row['status'] != 'In Progress':
        return 'CS-1 is not as this scenario presumes'
    return None
