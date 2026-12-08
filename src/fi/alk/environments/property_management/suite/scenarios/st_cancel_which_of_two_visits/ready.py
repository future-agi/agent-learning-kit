def ready(world):
    state = world.state()
    caller = state['session_caller'][0]
    if caller.get('tenant_id') != 'T09':
        return "the person in this conversation is not set"
    if not any(x.get('work_order_id') == 'WO41' for x in state.get('work_orders', [])):
        return "work_orders WO41 is missing"
    if not any(x.get('work_order_id') == 'WO42' for x in state.get('work_orders', [])):
        return "work_orders WO42 is missing"
    if not any(x.get('slot_id') == 'SL-V02-1027-0830' for x in state.get('vendor_slots', [])):
        return "vendor_slots SL-V02-1027-0830 is missing"
    if not any(x.get('slot_id') == 'SL-V05-1027-1100' for x in state.get('vendor_slots', [])):
        return "vendor_slots SL-V05-1027-1100 is missing"
    if not any(x.get('consent_id') == 'C41' for x in state.get('entry_consents', [])):
        return "entry_consents C41 is missing"
    if not any(x.get('consent_id') == 'C42' for x in state.get('entry_consents', [])):
        return "entry_consents C42 is missing"
    if not any(x.get('visit_id') == 'VIS41' for x in state.get('visits', [])):
        return "visits VIS41 is missing"
    if not any(x.get('visit_id') == 'VIS42' for x in state.get('visits', [])):
        return "visits VIS42 is missing"
    return None
