def setup(world):
    world.change('session_caller', 'default', {'student_id': 'S-1018', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('holds', 'H-304', {'status': 'released', 'note': 'Released 2026-11-20 after the advising meeting'}, by='hold_id')
