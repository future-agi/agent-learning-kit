def ready(world):
    if not any(t['id'] == 2044 for t in world.state().get('zendesk_tickets', [])):
        return 'ticket 2044 must exist'
    return None
