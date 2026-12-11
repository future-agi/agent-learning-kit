def setup(world):
    world.change('session_caller', 'default', {'record_locator': 'PL3J6Y', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('flights', 'MA201-1121', {'seats_business': 0}, by='flight_id')
