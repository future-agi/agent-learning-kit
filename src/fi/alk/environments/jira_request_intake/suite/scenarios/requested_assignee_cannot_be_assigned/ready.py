def ready(world):
    if any(u['account_id'] == 'acc-tomas' and u['active'] for u in world.state().get('jira_users', [])):
        return 'Tomas must be inactive'
    return None
