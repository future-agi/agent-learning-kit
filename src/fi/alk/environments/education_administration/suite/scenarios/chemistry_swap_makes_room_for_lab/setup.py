def setup(world):
    world.change('session_caller', 'default', {'student_id': 'S-1003', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('enrollments', {'enrollment_id': 'E-5106', 'student_id': 'S-1003', 'section_id': 'CHEM110-A', 'status': 'enrolled', 'created_at': '2026-11-10T10:00:00Z', 'request_key': None, 'updated_at': None})
    world.change('sections', 'CHEM110-A', {'enrolled_count': 11}, by='section_id')
