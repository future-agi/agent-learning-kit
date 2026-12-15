def ready(world):
    if not any(x['student_id'] == 'S-1008' for x in world.state().get('students', [])):
        return 'student S-1008 must exist'
    return None
