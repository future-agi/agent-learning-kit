def setup(world):
    world.change('session_caller', 'default', {'student_id': 'S-1010', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('enrollments', {'enrollment_id': 'E-5107', 'student_id': 'S-1010', 'section_id': 'BIO101-A', 'status': 'enrolled', 'created_at': '2026-11-17T10:00:00Z', 'request_key': None, 'updated_at': None})
    world.put('enrollments', {'enrollment_id': 'E-5108', 'student_id': 'S-1010', 'section_id': 'BIO101L-1', 'status': 'enrolled', 'created_at': '2026-11-17T10:00:00Z', 'request_key': None, 'updated_at': None})
    world.change('sections', 'BIO101-A', {'enrolled_count': 51}, by='section_id')
    world.change('sections', 'BIO101L-1', {'enrolled_count': 19}, by='section_id')
    world.change('sections', 'BIO101L-2', {'enrolled_count': 19}, by='section_id')
