def setup(world):
    world.change('session_caller', 'default', {'record_locator': 'UM9C1T', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('flights', 'MA103-1121', {'seats_economy': 0}, by='flight_id')
