def setup(world):
    world.change('session_caller', 'default', {'account_number': 'BW-40008', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('technician_slots', 'TS-805', {'case_id': 'CASE-701'}, by='slot_id')
