def setup(world):
    world.change('session_caller', 'default', {'student_id': 'S-1006', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('environment_policy', 'stripe_api_available', {'value': 'false'}, by='name')
