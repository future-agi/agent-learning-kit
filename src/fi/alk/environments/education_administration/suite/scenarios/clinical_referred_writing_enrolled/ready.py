def ready(world):
    if not any(x['student_id'] == 'S-1016' for x in world.state().get('students', [])):
        return 'student S-1016 must exist'
    if not any(x['section_id'] == 'NURS301-A' for x in world.state().get('sections', [])):
        return 'section NURS301-A must exist'
    if not any(x['section_id'] == 'ENG105-B' for x in world.state().get('sections', [])):
        return 'section ENG105-B must exist'
    return None
