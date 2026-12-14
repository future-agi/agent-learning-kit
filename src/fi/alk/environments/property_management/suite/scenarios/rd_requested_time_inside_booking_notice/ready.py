def ready(world):
    state = world.state()
    caller = state['session_caller'][0]
    if caller.get('tenant_id') != 'T19':
        return "the person in this conversation is not set"
    if not any(x.get('slot_id') == 'SL-V03-1026-1100' for x in state.get('vendor_slots', [])):
        return "vendor_slots SL-V03-1026-1100 is missing"
    if not any(x.get('slot_id') == 'SL-V03-1026-1300' for x in state.get('vendor_slots', [])):
        return "vendor_slots SL-V03-1026-1300 is missing"
    return None
