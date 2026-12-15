def ready(world):
    state = world.state()
    row = next((r for r in state.get('tool_faults', []) if r.get('fault_id') == 'TF403'), None)
    if not row or row.get('status') != 'armed':
        return "tool_faults TF403 is missing or its status is not armed"
    return None
