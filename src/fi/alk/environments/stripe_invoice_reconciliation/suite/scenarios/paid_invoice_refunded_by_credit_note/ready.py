def ready(world):
    if not any(c['id'] == 'cus_NW007' for c in world.state().get('stripe_customers', [])):
        return 'customer cus_NW007 must exist'
    return None
