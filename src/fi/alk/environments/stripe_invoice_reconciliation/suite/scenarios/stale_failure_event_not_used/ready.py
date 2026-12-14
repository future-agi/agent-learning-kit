def ready(world):
    if not any(c['id'] == 'cus_NW009' for c in world.state().get('stripe_customers', [])):
        return 'customer cus_NW009 must exist'
    return None
