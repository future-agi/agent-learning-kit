def ready(world):
    if not any(x['record_locator'] == 'MC3J8P' for x in world.state().get('bookings', [])):
        return 'booking MC3J8P must exist'
    if not any(x['flight_id'] == 'MA415-1121' for x in world.state().get('flights', [])):
        return 'flight MA415-1121 must exist'
    return None
