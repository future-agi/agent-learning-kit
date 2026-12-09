def ready(world):
    if not any(x['account_number'] == 'UA-50004' for x in world.state().get('accounts', [])):
        return 'account UA-50004 must exist'
    if not any(x['submission_id'] == 'SUB-299' for x in world.state().get('reading_submissions', [])):
        return 'SUB-299 must exist'
    return None
