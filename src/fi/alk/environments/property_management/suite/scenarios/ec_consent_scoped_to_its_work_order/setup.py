def setup(world):
    """Fatima Rahman reports a dead kitchen exhaust fan and wants the electrician to come under the permission she gave for Wednesday's pest visit (C01, WO04)."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T08", "staff_id": None}, by="id")
