def setup(world):
    world.change('session_caller', 'default', {'student_id': 'S-1016', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('permission_overrides', {'override_id': 'OV-805', 'student_id': 'S-1016', 'course_code': 'DATA201', 'section_id': None, 'kind': 'prerequisite', 'granted_by': 'Prof. Alice Moreno (advisor)', 'status': 'active', 'expires': '2027-01-22'})
