def ready(world):
    if not any(t['id'] == 2041 for t in world.state().get('zendesk_tickets', [])):
        return 'ticket 2041 must exist'
    return None
