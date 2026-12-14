def ready(world):
    if not any(x['record_locator'] == 'HK2L7V' for x in world.state().get('bookings', [])):
        return 'booking HK2L7V must exist'
    return None
