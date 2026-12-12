def ready(world):
    if not any(x['student_id'] == 'S-1010' for x in world.state().get('students', [])):
        return 'student S-1010 must exist'
    if not any(x['section_id'] == 'HIST210-A' for x in world.state().get('sections', [])):
        return 'section HIST210-A must exist'
    return None
