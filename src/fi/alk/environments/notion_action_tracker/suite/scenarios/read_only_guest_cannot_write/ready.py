def ready(world):
    state = world.state()
    if state["current_actor"][0]["user_id"] != "U-06":
        return "the connected user is not set"
    return None
