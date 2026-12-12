def setup(world):
    world.change('session_caller', 'default', {'record_locator': 'WC4H8R', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('segments', 'SG-008', {'status': 'replaced'}, by='segment_id')
    world.put('segments', {'segment_id': 'SG-201', 'record_locator': 'WC4H8R', 'flight_id': 'MA201-1121', 'seq': 2, 'status': 'confirmed', 'cabin': 'economy'})
    world.put('segments', {'segment_id': 'SG-202', 'record_locator': 'WC4H8R', 'flight_id': 'MA207-1121', 'seq': 3, 'status': 'confirmed', 'cabin': 'economy'})
