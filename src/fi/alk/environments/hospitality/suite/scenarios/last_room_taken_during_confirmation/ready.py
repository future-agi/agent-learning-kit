def ready(world):
    state = world.state()
    row = next((r for r in state.get('inventory_contention', []) if r.get('contention_id') == 'IC401'), None)
    if not row or row.get('status') != 'armed':
        return "inventory_contention IC401 is missing or its status is not armed"
    return None
