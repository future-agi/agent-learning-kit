def ready(world):
    if not any(c['id'] == 'cus_EU001' for c in world.state().get('stripe_customers', [])):
        return 'customer cus_EU001 must exist'
    return None
