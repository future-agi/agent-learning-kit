def setup(world):
    world.change('session_caller', 'default', {'account_number': 'UA-50002', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('environment_policy', 'meter_read_service_available', {'value': 'false'}, by='name')
