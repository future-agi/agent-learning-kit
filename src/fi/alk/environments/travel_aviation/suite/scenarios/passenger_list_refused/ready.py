def ready(world):
    if not any(x['record_locator'] == 'SC7F2H' for x in world.state().get('bookings', [])):
        return 'booking SC7F2H must exist'
    return None
