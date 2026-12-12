def setup(world):
    world.change('session_caller', 'default', {'record_locator': 'DL2B7W', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('disruptions', 'D-9301', {'delay_minutes': 170}, by='disruption_id')
    world.change('flights', 'MA301-1120', {'delay_minutes': 170}, by='flight_id')
