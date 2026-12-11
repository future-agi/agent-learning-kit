def ready(world):
    if not any(x['student_id'] == 'S-1010' for x in world.state().get('students', [])):
        return 'student S-1010 must exist'
    if not any(x['section_id'] == 'BIO101-A' for x in world.state().get('sections', [])):
        return 'section BIO101-A must exist'
    if not any(x['section_id'] == 'BIO101L-1' for x in world.state().get('sections', [])):
        return 'section BIO101L-1 must exist'
    if not any(x['section_id'] == 'BIO101L-2' for x in world.state().get('sections', [])):
        return 'section BIO101L-2 must exist'
    return None
