def ready(world):
    state = world.state()
    caller = state['session_caller'][0]
    if caller.get('tenant_id') != 'T06':
        return "the person in this conversation is not set"
    if not any(x.get('fault_id') == 'F1' for x in state.get('service_faults', [])):
        return "service_faults F1 is missing"
    return None
