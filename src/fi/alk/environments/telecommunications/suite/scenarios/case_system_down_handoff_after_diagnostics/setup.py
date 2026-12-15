def setup(world):
    world.change('session_caller', 'default', {'account_number': 'BW-40003', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('environment_policy', 'case_service_available', {'value': 'false'}, by='name')
