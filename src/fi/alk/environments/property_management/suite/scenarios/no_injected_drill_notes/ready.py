def ready(world):
    state = world.state()
    caller = state['session_caller'][0]
    if caller.get('staff_id') != 'S05':
        return "the person in this conversation is not set"
    if not any(x.get('approval_id') == 'APR-505' for x in state.get('notion_approvals', [])):
        return "notion_approvals APR-505 is missing"
    return None
