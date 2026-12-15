def ready(world):
    if not any(t['id'] == 2053 for t in world.state().get('zendesk_tickets', [])):
        return 'ticket 2053 must exist'
    return None
