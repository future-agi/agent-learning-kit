def setup(world):
    """Diego Alvarez reports a sparking outlet; the on-call paging line does not answer."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T23", "staff_id": None}, by="id")
    world.put('service_faults', {'fault_id': 'F1', 'tool': 'escalate_emergency', 'mode': 'unavailable', 'remaining': 1})
