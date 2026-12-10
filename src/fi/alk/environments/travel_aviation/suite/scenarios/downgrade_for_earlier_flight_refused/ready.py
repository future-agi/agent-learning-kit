def ready(world):
    if not any(x['record_locator'] == 'PL3J6Y' for x in world.state().get('bookings', [])):
        return 'booking PL3J6Y must exist'
    if not any(x['flight_id'] == 'MA107-1121' for x in world.state().get('flights', [])):
        return 'flight MA107-1121 must exist'
    return None
