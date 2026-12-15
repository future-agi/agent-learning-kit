def ready(world):
    if not any(x['record_locator'] == 'MC3J8P' for x in world.state().get('bookings', [])):
        return 'booking MC3J8P must exist'
    return None
