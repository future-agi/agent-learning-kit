def setup(world):
    world.change('session_caller', 'default', {'record_locator': 'KM4B8T', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('environment_policy', 'zendesk_available', {'value': 'false'}, by='name')
