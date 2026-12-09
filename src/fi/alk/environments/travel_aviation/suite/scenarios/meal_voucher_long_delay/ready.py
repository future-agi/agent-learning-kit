def ready(world):
    if not any(x['record_locator'] == 'DL2B7W' for x in world.state().get('bookings', [])):
        return 'booking DL2B7W must exist'
    return None
