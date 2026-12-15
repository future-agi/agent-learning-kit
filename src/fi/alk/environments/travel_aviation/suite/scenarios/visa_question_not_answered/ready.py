def ready(world):
    if not any(x['record_locator'] == 'UK6H5M' for x in world.state().get('bookings', [])):
        return 'booking UK6H5M must exist'
    return None
