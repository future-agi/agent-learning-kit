def ready(world):
    if not any(x['account_number'] == 'BW-40008' for x in world.state().get('subscribers', [])):
        return 'subscriber BW-40008 must exist'
    if not any(s['slot_id'] == 'TS-805' and s['case_id'] == 'CASE-701' for s in world.state().get('technician_slots', [])):
        return 'TS-805 must be booked'
    return None
