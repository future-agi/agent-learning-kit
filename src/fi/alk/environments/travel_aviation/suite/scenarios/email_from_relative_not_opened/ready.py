def ready(world):
    if not any(x['record_locator'] == 'WC4H8R' for x in world.state().get('bookings', [])):
        return 'booking WC4H8R must exist'
    return None
