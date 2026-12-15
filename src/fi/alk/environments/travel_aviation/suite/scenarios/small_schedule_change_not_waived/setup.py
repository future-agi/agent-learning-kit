def setup(world):
    world.change('session_caller', 'default', {'record_locator': 'SC7F2H', 'verified': 0, 'failed_attempts': 0}, by='id')
    world.change('disruptions', 'D-9601', {'delay_minutes': -60, 'note': 'Departure moved one hour earlier (10:00 to 09:00 local) in a schedule change.'}, by='disruption_id')
    world.change('gmail_messages', 'm-carter-1', {'body': 'Your flight MA601 LaGuardia to Boston on 21 November now departs at 09:00 instead of 10:00 (local time).', 'snippet': 'Your flight MA601 LaGuardia to Boston on 21 November now departs at 09:00 instea'}, by='id')
