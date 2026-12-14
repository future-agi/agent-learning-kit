def setup(world):
    """Creating Ben Carter's ticket fails: the work-order system is unavailable."""
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"tenant_id": "T19", "staff_id": None}, by="id")
    world.put('service_faults', {'fault_id': 'F1', 'tool': 'create_work_order', 'mode': 'unavailable', 'remaining': 1})
