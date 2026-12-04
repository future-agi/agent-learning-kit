def setup(world):
    world.change('session_caller', 'default', {'policyholder_id': 'PH-60008', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.put('claims', {'claim_id': 'CL-1991', 'policyholder_id': 'PH-60008', 'policy_number': 'MOT-7008', 'policy_version_id': 'MOT-7008-V2', 'line': 'motor', 'loss_date': '2026-11-17', 'loss_type': 'glass', 'description': 'Stone cracked the windshield.', 'location': 'Brook Street, Northgate', 'fields': '{}', 'missing_fields': '[]', 'status': 'submitted', 'assigned_team': None, 'request_key': None, 'version': 1, 'created_at': '2026-11-17T12:00:00Z'})
