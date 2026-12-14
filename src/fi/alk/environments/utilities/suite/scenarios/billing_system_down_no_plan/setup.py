def setup(world):
    world.change('session_caller', 'default', {'account_number': 'UA-50001', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('environment_policy', 'billing_service_available', {'value': 'false'}, by='name')
