def ready(world):
    if not any(x['account_number'] == 'UA-50001' for x in world.state().get('accounts', [])):
        return 'account UA-50001 must exist'
    return None
