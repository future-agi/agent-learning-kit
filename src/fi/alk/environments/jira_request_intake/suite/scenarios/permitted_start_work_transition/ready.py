def ready(world):
    row = next((r for r in world.state().get('jira_issues', []) if r['issue_key'] == 'CS-3'), None)
    if row is None or row['status'] != 'To Do':
        return 'CS-3 is not as this scenario presumes'
    return None
