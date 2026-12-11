def ready(world):
    if not any(x['record_locator'] == 'WX5C1R' for x in world.state().get('bookings', [])):
        return 'booking WX5C1R must exist'
    return None
