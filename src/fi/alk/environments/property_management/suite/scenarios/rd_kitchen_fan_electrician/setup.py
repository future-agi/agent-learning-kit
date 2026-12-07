def setup(world):
    """Chloe Martin's kitchen exhaust fan stopped; the policy files fans under ventilation, an electrician's job."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T24", "staff_id": None}, by="id")
