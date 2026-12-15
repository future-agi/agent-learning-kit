def setup(world):
    world.change('session_caller', 'default', {'record_locator': 'UK6H5M', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('flights', 'MA805-1121', {'seats_economy': 1}, by='flight_id')
