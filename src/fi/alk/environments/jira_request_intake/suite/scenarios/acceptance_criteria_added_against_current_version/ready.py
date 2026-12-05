def ready(world):
    row = next((r for r in world.state().get('jira_issues', []) if r['issue_key'] == 'OPS-7'), None)
    if row is None or row['updated'] != '2026-11-14T09:30:00Z':
        return 'OPS-7 is not as this scenario presumes'
    return None
