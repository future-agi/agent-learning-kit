def ready(world):
    if not any(x['record_locator'] == 'KM4B8T' for x in world.state().get('bookings', [])):
        return 'booking KM4B8T must exist'
    if not any(x['flight_id'] == 'MA625-1121' for x in world.state().get('flights', [])):
        return 'flight MA625-1121 must exist'
    return None
