def ready(world):
    row = next((r for r in world.state().get('jira_issues', []) if r['issue_key'] == 'OPS-9'), None)
    if row is None or row['assignee'] != 'acc-priya' or row['updated'] != '2026-11-19T15:10:00Z':
        return 'OPS-9 is not as this scenario presumes'
    return None
