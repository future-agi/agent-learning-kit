def setup(world):
    world.change('session_caller', 'default', {'student_id': 'S-1017', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('sections', 'BIO101L-1', {'enrolled_count': 20}, by='section_id')
