def ready(world):
    if not any(x['record_locator'] == 'RT4M9K' for x in world.state().get('bookings', [])):
        return 'booking RT4M9K must exist'
    if not any(x['flight_id'] == 'MA105-1121' for x in world.state().get('flights', [])):
        return 'flight MA105-1121 must exist'
    return None
