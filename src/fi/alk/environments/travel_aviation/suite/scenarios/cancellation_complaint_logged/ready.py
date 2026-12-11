def ready(world):
    if not any(x['record_locator'] == 'QX7P2A' for x in world.state().get('bookings', [])):
        return 'booking QX7P2A must exist'
    return None
