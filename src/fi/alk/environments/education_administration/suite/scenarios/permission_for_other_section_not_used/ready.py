def ready(world):
    if not any(x['student_id'] == 'S-1016' for x in world.state().get('students', [])):
        return 'student S-1016 must exist'
    if not any(x['section_id'] == 'CS150-W' for x in world.state().get('sections', [])):
        return 'section CS150-W must exist'
    return None
