def ready(world):
    if not any(x['record_locator'] == 'UK6H5M' for x in world.state().get('bookings', [])):
        return 'booking UK6H5M must exist'
    if not any(x['flight_id'] == 'MA805-1121' for x in world.state().get('flights', [])):
        return 'flight MA805-1121 must exist'
    return None
