def ready(world):
    if not any(x['record_locator'] == 'RB2K6N' for x in world.state().get('bookings', [])):
        return 'booking RB2K6N must exist'
    return None
