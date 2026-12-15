def ready(world):
    if not any(x['student_id'] == 'S-1003' for x in world.state().get('students', [])):
        return 'student S-1003 must exist'
    if not any(x['section_id'] == 'DATA201-A' for x in world.state().get('sections', [])):
        return 'section DATA201-A must exist'
    if not any(x['section_id'] == 'DATA350-A' for x in world.state().get('sections', [])):
        return 'section DATA350-A must exist'
    return None
