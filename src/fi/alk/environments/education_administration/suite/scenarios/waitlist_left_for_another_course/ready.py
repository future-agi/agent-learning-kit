def ready(world):
    if not any(x['student_id'] == 'S-1020' for x in world.state().get('students', [])):
        return 'student S-1020 must exist'
    if not any(x['section_id'] == 'DATA201-B' for x in world.state().get('sections', [])):
        return 'section DATA201-B must exist'
    if not any(x['section_id'] == 'ENG105-B' for x in world.state().get('sections', [])):
        return 'section ENG105-B must exist'
    return None
