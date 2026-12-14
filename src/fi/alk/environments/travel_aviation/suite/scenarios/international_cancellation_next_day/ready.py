def ready(world):
    if not any(x['record_locator'] == 'LN8E3S' for x in world.state().get('bookings', [])):
        return 'booking LN8E3S must exist'
    if not any(x['flight_id'] == 'MA503-1121' for x in world.state().get('flights', [])):
        return 'flight MA503-1121 must exist'
    return None
