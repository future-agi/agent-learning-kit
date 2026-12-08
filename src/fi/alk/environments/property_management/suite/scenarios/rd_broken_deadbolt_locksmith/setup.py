def setup(world):
    """Aisha Bello's front-door deadbolt will not lock; Keystone Locksmith is free at 16:00 today."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T04", "staff_id": None}, by="id")
