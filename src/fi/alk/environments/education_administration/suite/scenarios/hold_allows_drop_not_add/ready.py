def ready(world):
    if not any(x['student_id'] == 'S-1015' for x in world.state().get('students', [])):
        return 'student S-1015 must exist'
    if not any(x['section_id'] == 'DATA350-A' for x in world.state().get('sections', [])):
        return 'section DATA350-A must exist'
    if not any(x['section_id'] == 'MATH220-A' for x in world.state().get('sections', [])):
        return 'section MATH220-A must exist'
    return None
