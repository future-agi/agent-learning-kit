def ready(world):
    if not any(x['record_locator'] == 'WX5C1R' for x in world.state().get('bookings', [])):
        return 'booking WX5C1R must exist'
    if not any(x['flight_id'] == 'MA403-1121' for x in world.state().get('flights', [])):
        return 'flight MA403-1121 must exist'
    return None
