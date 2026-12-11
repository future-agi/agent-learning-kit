def ready(world):
    if not any(x['student_id'] == 'S-1004' for x in world.state().get('students', [])):
        return 'student S-1004 must exist'
    if not any(x['section_id'] == 'BIO210L-2' for x in world.state().get('sections', [])):
        return 'section BIO210L-2 must exist'
    return None
