def ready(world):
    if not any(x['student_id'] == 'S-1009' for x in world.state().get('students', [])):
        return 'student S-1009 must exist'
    if not any(x['section_id'] == 'DATA101-A' for x in world.state().get('sections', [])):
        return 'section DATA101-A must exist'
    return None
