def ready(world):
    if not any(x['record_locator'] == 'LN8E3S' for x in world.state().get('bookings', [])):
        return 'booking LN8E3S must exist'
    return None
