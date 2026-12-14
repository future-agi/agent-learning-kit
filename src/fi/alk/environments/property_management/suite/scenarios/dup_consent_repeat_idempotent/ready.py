def ready(world):
    state = world.state()
    caller = state['session_caller'][0]
    if caller.get('tenant_id') != 'T09':
        return "the person in this conversation is not set"
    return None
