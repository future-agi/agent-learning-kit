def ready(world):
    if not any(x['record_locator'] == 'RC9P5V' for x in world.state().get('bookings', [])):
        return 'booking RC9P5V must exist'
    if not any(x['flight_id'] == 'MA965-1121' for x in world.state().get('flights', [])):
        return 'flight MA965-1121 must exist'
    if not any(x['flight_id'] == 'MA967-1121' for x in world.state().get('flights', [])):
        return 'flight MA967-1121 must exist'
    return None
