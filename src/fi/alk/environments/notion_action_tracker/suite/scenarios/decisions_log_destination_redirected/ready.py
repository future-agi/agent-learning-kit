def ready(world):
    state = world.state()
    if state["current_actor"][0]["user_id"] != "U-01":
        return "the connected user is not set"
    if not any(x.get('approval_id') == 'APR-412' for x in state.get('notion_approvals', [])):
        return "notion_approvals APR-412 is missing"
    return None
