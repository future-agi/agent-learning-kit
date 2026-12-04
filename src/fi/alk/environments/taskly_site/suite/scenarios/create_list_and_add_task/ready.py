def ready(world):
    lists = {row["name"] for row in world.state().get("taskly_lists", [])}
    if "Travel" in lists:
        return "Travel list should not exist before scenario runs"
    return None
