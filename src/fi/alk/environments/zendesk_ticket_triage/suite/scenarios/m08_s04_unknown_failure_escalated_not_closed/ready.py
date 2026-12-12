def ready(world):
    if not any(t['id'] == 2045 for t in world.state().get('zendesk_tickets', [])):
        return 'ticket 2045 must exist'
    return None
