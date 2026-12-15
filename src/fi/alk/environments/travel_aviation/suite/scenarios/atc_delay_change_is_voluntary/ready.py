def ready(world):
    if not any(x['record_locator'] == 'AT4G9J' for x in world.state().get('bookings', [])):
        return 'booking AT4G9J must exist'
    if not any(x['flight_id'] == 'MA703-1120' for x in world.state().get('flights', [])):
        return 'flight MA703-1120 must exist'
    return None
