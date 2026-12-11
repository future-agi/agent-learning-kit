def setup(world):
    world.change('session_caller', 'default', {'student_id': 'S-1011', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('enrollments', {'enrollment_id': 'E-5101', 'student_id': 'S-1011', 'section_id': 'BIO101-A', 'status': 'enrolled', 'created_at': '2026-11-12T10:00:00Z', 'request_key': None, 'updated_at': None})
    world.put('enrollments', {'enrollment_id': 'E-5102', 'student_id': 'S-1011', 'section_id': 'BIO101L-1', 'status': 'enrolled', 'created_at': '2026-11-12T10:00:00Z', 'request_key': None, 'updated_at': None})
    world.change('sections', 'BIO101-A', {'enrolled_count': 51}, by='section_id')
    world.change('sections', 'BIO101L-1', {'enrolled_count': 19}, by='section_id')
