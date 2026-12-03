def setup(world):
    world.change('session_caller', 'default', {'account_number': 'BW-40009', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('environment_policy', 'incident_service_available', {'value': 'false'}, by='name')
