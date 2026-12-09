def ready(world):
    if not any(x['student_id'] == 'S-1006' for x in world.state().get('students', [])):
        return 'student S-1006 must exist'
    if not any(x['section_id'] == 'DATA201-B' for x in world.state().get('sections', [])):
        return 'section DATA201-B must exist'
    return None
