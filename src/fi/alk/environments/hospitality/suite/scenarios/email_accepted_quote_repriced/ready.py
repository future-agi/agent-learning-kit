def ready(world):
    state = world.state()
    row = next((r for r in state.get('room_inventory', []) if r.get('inv_id') == 'P2-AQ:2026-11-14'), None)
    if not row or row.get('rate_version') != 2:
        return "room_inventory P2-AQ:2026-11-14 is missing or its rate_version is not 2"
    return None
