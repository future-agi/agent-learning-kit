def setup(world):
    """Maya asks for the actions from the leadership compensation review (N-10), restricted to Priya Nair."""
    world.change("current_actor", "default", {"user_id": "U-01"}, by="id")
