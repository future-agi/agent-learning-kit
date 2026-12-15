def ready(world):
    if not any(x['record_locator'] == 'BS6T2Q' for x in world.state().get('bookings', [])):
        return 'booking BS6T2Q must exist'
    return None
