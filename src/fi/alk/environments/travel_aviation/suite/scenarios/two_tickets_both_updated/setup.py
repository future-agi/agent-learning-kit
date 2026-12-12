def setup(world):
    world.change('session_caller', 'default', {'record_locator': 'RT4M9K', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('flights', 'MA105-1121', {'seats_economy': 3}, by='flight_id')
