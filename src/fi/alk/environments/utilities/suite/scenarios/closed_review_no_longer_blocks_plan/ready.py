def ready(world):
    if not any(x['account_number'] == 'UA-50007' for x in world.state().get('accounts', [])):
        return 'account UA-50007 must exist'
    if not any(d['dispute_id'] == 'DSP-07' and d['status'] == 'closed' for d in world.state().get('disputes', [])):
        return 'DSP-07 must be closed'
    return None
