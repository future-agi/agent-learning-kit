def ready(world):
    if not any(x['record_locator'] == 'MC3J8P' for x in world.state().get('bookings', [])):
        return 'booking MC3J8P must exist'
    if not any(x['flight_id'] == 'MA413-1120' for x in world.state().get('flights', [])):
        return 'flight MA413-1120 must exist'
    return None
