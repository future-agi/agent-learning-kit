def ready(world):
    if not any(x['student_id'] == 'S-1015' for x in world.state().get('students', [])):
        return 'student S-1015 must exist'
    return None
