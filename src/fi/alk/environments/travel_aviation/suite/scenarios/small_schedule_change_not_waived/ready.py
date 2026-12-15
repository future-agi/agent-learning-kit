def ready(world):
    if not any(x['record_locator'] == 'SC7F2H' for x in world.state().get('bookings', [])):
        return 'booking SC7F2H must exist'
    if not any(x['flight_id'] == 'MA603-1121' for x in world.state().get('flights', [])):
        return 'flight MA603-1121 must exist'
    return None
