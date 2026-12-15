def setup(world):
    world.change('session_caller', 'default', {'student_id': 'S-1020', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('sections', 'DATA201-B', {'enrolled_count': 29}, by='section_id')
