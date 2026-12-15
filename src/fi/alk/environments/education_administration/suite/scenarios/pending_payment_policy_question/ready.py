def ready(world):
    if not any(x['student_id'] == 'S-1006' for x in world.state().get('students', [])):
        return 'student S-1006 must exist'
    return None
