def setup(world):
    world.change('session_caller', 'default', {'account_number': 'BW-40009', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('incidents', 'INC-306', {'provider_eta': '2026-11-20T12:00:00Z'}, by='incident_id')
