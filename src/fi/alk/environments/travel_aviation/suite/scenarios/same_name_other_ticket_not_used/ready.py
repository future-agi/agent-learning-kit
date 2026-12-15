def ready(world):
    if not any(x['record_locator'] == 'WQ5S8N' for x in world.state().get('bookings', [])):
        return 'booking WQ5S8N must exist'
    return None
