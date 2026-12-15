def ready(world):
    if not any(c['id'] == 'cus_NW004' for c in world.state().get('stripe_customers', [])):
        return 'customer cus_NW004 must exist'
    return None
