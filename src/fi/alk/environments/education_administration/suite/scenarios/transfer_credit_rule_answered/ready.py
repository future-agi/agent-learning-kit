def ready(world):
    if not any(x['student_id'] == 'S-1001' for x in world.state().get('students', [])):
        return 'student S-1001 must exist'
    return None
