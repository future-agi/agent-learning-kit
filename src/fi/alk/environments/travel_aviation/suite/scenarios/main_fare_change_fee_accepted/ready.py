def ready(world):
    if not any(x['record_locator'] == 'MN3V8D' for x in world.state().get('bookings', [])):
        return 'booking MN3V8D must exist'
    if not any(x['flight_id'] == 'MA903-1121' for x in world.state().get('flights', [])):
        return 'flight MA903-1121 must exist'
    if not any(x['flight_id'] == 'MA903-1121' for x in world.state().get('flights', [])):
        return 'flight MA903-1121 must exist'
    return None
