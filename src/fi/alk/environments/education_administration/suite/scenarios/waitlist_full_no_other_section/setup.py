def setup(world):
    world.change('session_caller', 'default', {'student_id': 'S-1018', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('holds', 'H-304', {'status': 'released'}, by='hold_id')
    world.change('sections', 'CS250-A', {'waitlist_capacity': 1}, by='section_id')
