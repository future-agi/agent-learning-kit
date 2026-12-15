def setup(world):
    world.change('session_caller', 'default', {'student_id': 'S-1001', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('environment_policy', 'registration_service_available', {'value': 'false'}, by='name')
    world.change('waitlist_entries', 'W-7002', {'status': 'withdrawn'}, by='entry_id')
