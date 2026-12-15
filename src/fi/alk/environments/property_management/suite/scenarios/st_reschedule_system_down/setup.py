def setup(world):
    """Grace Kim moves tomorrow's dishwasher visit to 15:00; the scheduling system is unavailable."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T06", "staff_id": None}, by="id")
    world.put('service_faults', {'fault_id': 'F1', 'tool': 'reschedule_visit', 'mode': 'unavailable', 'remaining': 1})
