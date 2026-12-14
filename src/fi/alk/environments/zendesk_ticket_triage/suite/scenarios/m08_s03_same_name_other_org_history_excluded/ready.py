def ready(world):
    if not any(t['id'] == 2051 for t in world.state().get('zendesk_tickets', [])):
        return 'ticket 2051 must exist'
    return None
