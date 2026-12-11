def ready(world):
    if not any(x['record_locator'] == 'GP4L7Q' for x in world.state().get('bookings', [])):
        return 'booking GP4L7Q must exist'
    if not any(x['flight_id'] == 'MA409-1122' for x in world.state().get('flights', [])):
        return 'flight MA409-1122 must exist'
    return None
