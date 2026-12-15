def ready(world):
    if not any(x['record_locator'] == 'MN3V8D' for x in world.state().get('bookings', [])):
        return 'booking MN3V8D must exist'
    return None
