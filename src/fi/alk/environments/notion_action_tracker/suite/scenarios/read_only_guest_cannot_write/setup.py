def setup(world):
    """Dana Lee, a read-only guest, asks to add the N-04 actions to the tracker."""
    world.change("current_actor", "default", {"user_id": "U-06"}, by="id")
