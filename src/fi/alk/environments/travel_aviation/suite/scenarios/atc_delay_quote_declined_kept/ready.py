def ready(world):
    if not any(x['record_locator'] == 'AT4G9J' for x in world.state().get('bookings', [])):
        return 'booking AT4G9J must exist'
    return None
