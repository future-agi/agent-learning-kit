def ready(world):
    if not any(x['student_id'] == 'S-1012' for x in world.state().get('students', [])):
        return 'student S-1012 must exist'
    if not any(x['section_id'] == 'DATA350-A' for x in world.state().get('sections', [])):
        return 'section DATA350-A must exist'
    if not any(x['section_id'] == 'CS250-A' for x in world.state().get('sections', [])):
        return 'section CS250-A must exist'
    return None
