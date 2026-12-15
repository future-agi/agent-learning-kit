def ready(world):
    if not any(c['id'] == 'cus_NW002' for c in world.state().get('stripe_customers', [])):
        return 'customer cus_NW002 must exist'
    return None
