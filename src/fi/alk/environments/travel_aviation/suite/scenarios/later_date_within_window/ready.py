def ready(world):
    if not any(x['record_locator'] == 'FZ2R6C' for x in world.state().get('bookings', [])):
        return 'booking FZ2R6C must exist'
    if not any(x['flight_id'] == 'MA629-1122' for x in world.state().get('flights', [])):
        return 'flight MA629-1122 must exist'
    return None
