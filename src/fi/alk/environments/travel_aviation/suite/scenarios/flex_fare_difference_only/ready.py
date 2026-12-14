def ready(world):
    if not any(x['record_locator'] == 'FX9K4L' for x in world.state().get('bookings', [])):
        return 'booking FX9K4L must exist'
    if not any(x['flight_id'] == 'MA913-1121' for x in world.state().get('flights', [])):
        return 'flight MA913-1121 must exist'
    return None
