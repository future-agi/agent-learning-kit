def ready(world):
    if not any(x['record_locator'] == 'RT4M9K' for x in world.state().get('bookings', [])):
        return 'booking RT4M9K must exist'
    return None
