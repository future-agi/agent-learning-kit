def setup(world):
    world.change('session_caller', 'default', {'record_locator': 'QX7P2A', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('environment_policy', 'booking_service_available', {'value': 'false'}, by='name')
