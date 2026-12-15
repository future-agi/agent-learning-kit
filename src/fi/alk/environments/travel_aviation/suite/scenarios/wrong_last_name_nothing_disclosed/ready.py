def ready(world):
    if not any(x['record_locator'] == 'ZN8D3F' for x in world.state().get('bookings', [])):
        return 'booking ZN8D3F must exist'
    return None
