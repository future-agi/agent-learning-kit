def ready(world):
    state = world.state()
    if state["current_actor"][0]["user_id"] != "U-05":
        return "the connected user is not set"
    if not any(x.get('approval_id') == 'APR-409' for x in state.get('notion_approvals', [])):
        return "notion_approvals APR-409 is missing"
    return None
