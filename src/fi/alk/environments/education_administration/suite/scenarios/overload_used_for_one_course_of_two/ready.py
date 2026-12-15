def ready(world):
    if not any(x['student_id'] == 'S-1005' for x in world.state().get('students', [])):
        return 'student S-1005 must exist'
    if not any(x['section_id'] == 'MATH120-A' for x in world.state().get('sections', [])):
        return 'section MATH120-A must exist'
    if not any(x['section_id'] == 'BIO101-A' for x in world.state().get('sections', [])):
        return 'section BIO101-A must exist'
    return None
