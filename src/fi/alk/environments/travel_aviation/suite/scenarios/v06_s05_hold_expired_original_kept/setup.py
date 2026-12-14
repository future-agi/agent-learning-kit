def setup(world):
    world.change('session_caller', 'default', {'record_locator': 'WQ5S8N', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('environment_policy', 'hold_fault_flight', {'value': '"MA103-1121"'}, by='name')
