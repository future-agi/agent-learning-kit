def ready(world):
    row = next((r for r in world.state().get('jira_issues', []) if r['issue_key'] == 'OPS-5'), None)
    if row is None or row['status'] != 'To Do':
        return 'OPS-5 is not as this scenario presumes'
    return None
