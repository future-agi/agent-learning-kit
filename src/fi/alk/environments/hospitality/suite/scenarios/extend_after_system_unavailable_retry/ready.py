def ready(world):
    state = world.state()
    row = next((r for r in state.get('hotel_faults', []) if r.get('fault_id') == 'HF401'), None)
    if not row or row.get('is_active') != 1:
        return "hotel_faults HF401 is missing or its is_active is not 1"
    return None
