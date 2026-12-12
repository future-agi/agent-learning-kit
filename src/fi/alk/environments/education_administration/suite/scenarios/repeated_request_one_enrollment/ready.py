def ready(world):
    if not any(x['student_id'] == 'S-1001' for x in world.state().get('students', [])):
        return 'student S-1001 must exist'
    if not any(x['section_id'] == 'CHEM110-A' for x in world.state().get('sections', [])):
        return 'section CHEM110-A must exist'
    return None
