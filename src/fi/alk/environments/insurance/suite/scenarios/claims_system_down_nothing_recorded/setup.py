def setup(world):
    world.change('session_caller', 'default', {'policyholder_id': 'PH-60001', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('environment_policy', 'claims_service_available', {'value': 'false'}, by='name')
