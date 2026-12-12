def setup(world):
    world.change('session_caller', 'default', {'student_id': 'S-1012', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('advisor_reviews', {'review_id': 'AR-905', 'student_id': 'S-1012', 'kind': 'prerequisite_review', 'course_code': 'DATA350', 'section_id': None, 'status': 'declined', 'details': 'Asked for CS250 to be waived for DATA350.', 'created_at': '2026-11-12T10:00:00Z', 'request_key': None, 'routed_to': 'ADV-1'})
