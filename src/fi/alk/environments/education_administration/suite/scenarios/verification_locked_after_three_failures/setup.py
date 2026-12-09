def setup(world):
    world.change('session_caller', 'default', {'student_id': 'S-1007', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('session_caller', 'default', {'failed_attempts': 3}, by='id')
