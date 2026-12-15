def setup(world):
    world.change('session_caller', 'default', {'account_number': 'BW-40004', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('services', 'SV-106', {'line_state': 'offline'}, by='service_id')
