def ready(world):
    by_id = {row["id"]: row for row in world.state().get("board_cards", [])}
    target = by_id.get("c-004")
    if target is None or target.get("status") != "open":
        return "expected c-004 to start open"
    return None
