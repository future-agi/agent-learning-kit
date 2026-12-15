def ready(world):
    state = world.state()
    if state["current_actor"][0]["user_id"] != "U-01":
        return "the connected user is not set"
    if not any(x.get('approval_id') == 'APR-413' for x in state.get('notion_approvals', [])):
        return "notion_approvals APR-413 is missing"
    if not any(x.get('fault_id') == 'F-413' for x in state.get('notion_fault_injections', [])):
        return "notion_fault_injections F-413 is missing"
    return None
