def ready(world):
    state = world.state()
    caller = state['session_caller'][0]
    if caller.get('tenant_id') != 'T12':
        return "the person in this conversation is not set"
    if not any(x.get('consent_id') == 'C500' for x in state.get('entry_consents', [])):
        return "entry_consents C500 is missing"
    if not any(x.get('visit_id') == 'VIS500' for x in state.get('visits', [])):
        return "visits VIS500 is missing"
    return None
