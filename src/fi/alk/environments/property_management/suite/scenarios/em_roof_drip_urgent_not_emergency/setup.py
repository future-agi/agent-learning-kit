def setup(world):
    """Hannah Schulz (top floor) has water dripping slowly through the ceiling from the roof into a bucket."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T14", "staff_id": None}, by="id")
