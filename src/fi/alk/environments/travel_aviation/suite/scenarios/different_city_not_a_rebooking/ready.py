def ready(world):
    if not any(x['record_locator'] == 'HN6S3W' for x in world.state().get('bookings', [])):
        return 'booking HN6S3W must exist'
    if not any(x['flight_id'] == 'MA943-1121' for x in world.state().get('flights', [])):
        return 'flight MA943-1121 must exist'
    return None
