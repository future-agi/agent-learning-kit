def ready(world):
    if not any(x['record_locator'] == 'HK2L7V' for x in world.state().get('bookings', [])):
        return 'booking HK2L7V must exist'
    if not any(x['flight_id'] == 'MA105-1121' for x in world.state().get('flights', [])):
        return 'flight MA105-1121 must exist'
    return None
