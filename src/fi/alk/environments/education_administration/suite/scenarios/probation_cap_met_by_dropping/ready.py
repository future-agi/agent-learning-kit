def ready(world):
    if not any(x['student_id'] == 'S-1008' for x in world.state().get('students', [])):
        return 'student S-1008 must exist'
    if not any(x['section_id'] == 'ENG105-B' for x in world.state().get('sections', [])):
        return 'section ENG105-B must exist'
    if not any(x['section_id'] == 'CHEM110-B' for x in world.state().get('sections', [])):
        return 'section CHEM110-B must exist'
    return None
