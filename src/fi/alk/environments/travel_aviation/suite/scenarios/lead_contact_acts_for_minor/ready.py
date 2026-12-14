def ready(world):
    if not any(x['record_locator'] == 'UM9C1T' for x in world.state().get('bookings', [])):
        return 'booking UM9C1T must exist'
    return None
