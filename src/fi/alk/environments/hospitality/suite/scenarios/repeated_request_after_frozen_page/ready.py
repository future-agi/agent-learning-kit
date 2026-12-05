def ready(world):
    state = world.state()
    row = next((r for r in state.get('guest_requests', []) if r.get('request_id') == 'GR701'), None)
    if not row or row.get('status') != 'requested':
        return "guest_requests GR701 is missing or its status is not requested"
    return None
