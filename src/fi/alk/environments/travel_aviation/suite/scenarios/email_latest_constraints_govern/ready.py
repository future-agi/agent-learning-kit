def ready(world):
    if not any(x['record_locator'] == 'QX7P2A' for x in world.state().get('bookings', [])):
        return 'booking QX7P2A must exist'
    if not any(x['flight_id'] == 'MA107-1121' for x in world.state().get('flights', [])):
        return 'flight MA107-1121 must exist'
    return None
