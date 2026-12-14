def setup(world):
    """Yara Haddad's shower drains slowly; she is only home Thursday 15:00-17:00."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T18", "staff_id": None}, by="id")
