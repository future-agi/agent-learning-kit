def setup(world):
    world.change('session_caller', 'default', {'record_locator': 'SC7F2H', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('disruptions', 'D-9601', {'delay_minutes': -60, 'note': 'Departure moved one hour earlier (11:00 to 10:00 local) in a schedule change.'}, by='disruption_id')
