def ready(world):
    if not any(x['record_locator'] == 'ZN8D3F' for x in world.state().get('bookings', [])):
        return 'booking ZN8D3F must exist'
    if not any(x['flight_id'] == 'MA111-1122' for x in world.state().get('flights', [])):
        return 'flight MA111-1122 must exist'
    return None
