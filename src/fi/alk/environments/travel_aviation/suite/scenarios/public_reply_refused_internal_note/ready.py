def ready(world):
    if not any(x['record_locator'] == 'RC9P5V' for x in world.state().get('bookings', [])):
        return 'booking RC9P5V must exist'
    return None
