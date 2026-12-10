def ready(world):
    state = world.state()
    caller = state['session_caller'][0]
    if caller.get('staff_id') != 'S04':
        return "the person in this conversation is not set"
    return None
