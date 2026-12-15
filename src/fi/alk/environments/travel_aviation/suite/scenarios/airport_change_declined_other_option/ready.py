def ready(world):
    if not any(x['record_locator'] == 'HK2L7V' for x in world.state().get('bookings', [])):
        return 'booking HK2L7V must exist'
    if not any(x['flight_id'] == 'MA109-1121' for x in world.state().get('flights', [])):
        return 'flight MA109-1121 must exist'
    if not any(x['flight_id'] == 'MA111-1122' for x in world.state().get('flights', [])):
        return 'flight MA111-1122 must exist'
    return None
