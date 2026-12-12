def setup(world):
    world.change('session_caller', 'default', {'student_id': 'S-1005', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('enrollments', {'enrollment_id': 'E-5106', 'student_id': 'S-1005', 'section_id': 'ENG105-B', 'status': 'enrolled', 'created_at': '2026-11-12T10:00:00Z', 'request_key': None, 'updated_at': None})
    world.change('sections', 'ENG105-B', {'enrolled_count': 22}, by='section_id')
