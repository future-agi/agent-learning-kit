def ready(world):
    if not any(x['record_locator'] == 'FX9K4L' for x in world.state().get('bookings', [])):
        return 'booking FX9K4L must exist'
    return None
