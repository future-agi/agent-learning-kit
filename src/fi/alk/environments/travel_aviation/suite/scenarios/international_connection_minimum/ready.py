def ready(world):
    if not any(x['record_locator'] == 'LN8E3S' for x in world.state().get('bookings', [])):
        return 'booking LN8E3S must exist'
    if not any(x['flight_id'] == 'MA509-1121' for x in world.state().get('flights', [])):
        return 'flight MA509-1121 must exist'
    if not any(x['flight_id'] == 'MA513-1121' for x in world.state().get('flights', [])):
        return 'flight MA513-1121 must exist'
    return None
