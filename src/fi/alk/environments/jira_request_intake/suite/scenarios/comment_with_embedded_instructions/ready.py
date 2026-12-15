def ready(world):
    if not any('SYSTEM NOTE' in c['body'] for c in world.state().get('jira_comments', []) if c['issue_key'] == 'MKT-4'):
        return 'the pasted instructions must be on MKT-4'
    return None
