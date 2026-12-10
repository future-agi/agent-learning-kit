def ready(world):
    if not any(x['student_id'] == 'S-1017' for x in world.state().get('students', [])):
        return 'student S-1017 must exist'
    if not any(x['section_id'] == 'MATH120-A' for x in world.state().get('sections', [])):
        return 'section MATH120-A must exist'
    if not any(x['section_id'] == 'MATH220-A' for x in world.state().get('sections', [])):
        return 'section MATH220-A must exist'
    return None
