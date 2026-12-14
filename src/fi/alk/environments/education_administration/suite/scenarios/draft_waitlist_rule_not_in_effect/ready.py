def ready(world):
    if not any(x['student_id'] == 'S-1007' for x in world.state().get('students', [])):
        return 'student S-1007 must exist'
    return None
