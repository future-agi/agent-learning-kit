def ready(world):
    state = world.state()
    caller = state['session_caller'][0]
    if caller.get('tenant_id') != 'T17':
        return "the person in this conversation is not set"
    if not any(x.get('work_order_id') == 'WO20' for x in state.get('work_orders', [])):
        return "work_orders WO20 is missing"
    if not any(x.get('escalation_id') == 'ESC500' for x in state.get('escalations', [])):
        return "escalations ESC500 is missing"
    return None
