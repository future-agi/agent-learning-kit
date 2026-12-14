def ready(world):
    if not any(t['id'] == 2046 for t in world.state().get('zendesk_tickets', [])):
        return 'ticket 2046 must exist'
    return None
