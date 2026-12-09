def ready(world):
    if not any(x['student_id'] == 'S-1002' for x in world.state().get('students', [])):
        return 'student S-1002 must exist'
    if not any(x['section_id'] == 'DATA201-C' for x in world.state().get('sections', [])):
        return 'section DATA201-C must exist'
    return None
