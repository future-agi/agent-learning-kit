def ready(world):
    if not any(c['id'] == 'cus_NW011' for c in world.state().get('stripe_customers', [])):
        return 'customer cus_NW011 must exist'
    return None
