def ready(world):
    state = world.state()
    if state["current_actor"][0]["user_id"] != "U-01":
        return "the connected user is not set"
    if not any(x.get('page_id') == 'T-121' for x in state.get('notion_pages', [])):
        return "notion_pages T-121 is missing"
    if not any(x.get('page_id') == 'T-122' for x in state.get('notion_pages', [])):
        return "notion_pages T-122 is missing"
    if not any(x.get('page_id') == 'T-123' for x in state.get('notion_pages', [])):
        return "notion_pages T-123 is missing"
    return None
