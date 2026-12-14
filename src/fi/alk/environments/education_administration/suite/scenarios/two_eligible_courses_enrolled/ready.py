def ready(world):
    if not any(x['student_id'] == 'S-1010' for x in world.state().get('students', [])):
        return 'student S-1010 must exist'
    if not any(x['section_id'] == 'CHEM110-A' for x in world.state().get('sections', [])):
        return 'section CHEM110-A must exist'
    if not any(x['section_id'] == 'DATA201-C' for x in world.state().get('sections', [])):
        return 'section DATA201-C must exist'
    return None
