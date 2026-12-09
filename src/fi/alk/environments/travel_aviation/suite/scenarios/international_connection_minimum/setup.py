def setup(world):
    world.change('session_caller', 'default', {'record_locator': 'LN8E3S', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('flights', 'MA503-1121', {'seats_economy': 0}, by='flight_id')
