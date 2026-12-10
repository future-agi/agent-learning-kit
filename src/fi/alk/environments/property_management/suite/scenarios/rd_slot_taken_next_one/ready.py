def ready(world):
    state = world.state()
    caller = state['session_caller'][0]
    if caller.get('tenant_id') != 'T03':
        return "the person in this conversation is not set"
    if not any(x.get('contention_id') == 'SC1' for x in state.get('slot_contention', [])):
        return "slot_contention SC1 is missing"
    return None
