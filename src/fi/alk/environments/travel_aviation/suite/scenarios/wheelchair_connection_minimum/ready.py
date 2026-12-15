def ready(world):
    if not any(x['record_locator'] == 'WC4H8R' for x in world.state().get('bookings', [])):
        return 'booking WC4H8R must exist'
    if not any(x['flight_id'] == 'MA201-1121' for x in world.state().get('flights', [])):
        return 'flight MA201-1121 must exist'
    if not any(x['flight_id'] == 'MA207-1121' for x in world.state().get('flights', [])):
        return 'flight MA207-1121 must exist'
    return None
