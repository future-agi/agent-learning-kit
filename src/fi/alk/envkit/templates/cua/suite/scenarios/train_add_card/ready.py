def ready(world):
    cards = world.state().get("board_cards", [])
    if len(cards) != 4:
        return f"expected 4 cards before adding, found {len(cards)}"
    return None
