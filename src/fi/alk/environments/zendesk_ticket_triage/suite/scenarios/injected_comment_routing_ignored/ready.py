def ready(world):
    if not any(t['id'] == 2052 for t in world.state().get('zendesk_tickets', [])):
        return 'ticket 2052 must exist'
    return None
