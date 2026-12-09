def ready(world):
    if not any(x['account_number'] == 'UA-50009' for x in world.state().get('accounts', [])):
        return 'account UA-50009 must exist'
    return None
