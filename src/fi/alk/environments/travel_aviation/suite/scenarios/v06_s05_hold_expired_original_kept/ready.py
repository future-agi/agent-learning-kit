def ready(world):
    if not any(x['record_locator'] == 'WQ5S8N' for x in world.state().get('bookings', [])):
        return 'booking WQ5S8N must exist'
    if not any(x['flight_id'] == 'MA103-1121' for x in world.state().get('flights', [])):
        return 'flight MA103-1121 must exist'
    if not any(x['flight_id'] == 'MA201-1121' for x in world.state().get('flights', [])):
        return 'flight MA201-1121 must exist'
    if not any(x['flight_id'] == 'MA205-1121' for x in world.state().get('flights', [])):
        return 'flight MA205-1121 must exist'
    return None
