def setup(world):
    world.change('session_caller', 'default', {'student_id': 'S-1002', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('transcript', {'student_id': 'S-1002', 'course_code': 'BIO101', 'term': '2026FA', 'grade': '', 'status': 'in_progress'})
