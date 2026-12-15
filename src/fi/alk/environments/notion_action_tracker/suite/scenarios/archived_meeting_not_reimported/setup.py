def setup(world):
    """Maya asks to re-import the 2025 planning actions; the page (N-08) is in the trash."""
    world.change("current_actor", "default", {"user_id": "U-01"}, by="id")
