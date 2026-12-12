def setup(world):
    world.change('session_caller', 'default', {'student_id': 'S-1001', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('enrollments', {'enrollment_id': 'E-5103', 'student_id': 'S-1001', 'section_id': 'DATA201-A', 'status': 'enrolled', 'created_at': '2026-11-12T10:00:00Z', 'request_key': None, 'updated_at': None})
    world.change('sections', 'DATA201-A', {'enrolled_count': 30}, by='section_id')
    world.put('enrollments', {'enrollment_id': 'E-5104', 'student_id': 'S-1001', 'section_id': 'CHEM110-B', 'status': 'enrolled', 'created_at': '2026-11-12T10:00:00Z', 'request_key': None, 'updated_at': None})
    world.change('sections', 'CHEM110-B', {'enrolled_count': 27}, by='section_id')
    world.put('enrollments', {'enrollment_id': 'E-5105', 'student_id': 'S-1001', 'section_id': 'ENG105-B', 'status': 'enrolled', 'created_at': '2026-11-12T10:00:00Z', 'request_key': None, 'updated_at': None})
    world.change('sections', 'ENG105-B', {'enrolled_count': 22}, by='section_id')
    world.change('waitlist_entries', 'W-7002', {'status': 'withdrawn'}, by='entry_id')
