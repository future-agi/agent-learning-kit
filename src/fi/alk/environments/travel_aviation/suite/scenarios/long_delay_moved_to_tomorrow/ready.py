def ready(world):
    if not any(x['record_locator'] == 'DL2B7W' for x in world.state().get('bookings', [])):
        return 'booking DL2B7W must exist'
    if not any(x['flight_id'] == 'MA305-1121' for x in world.state().get('flights', [])):
        return 'flight MA305-1121 must exist'
    return None
