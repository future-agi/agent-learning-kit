def setup(world):
    """The base world, with the person in this conversation named."""
    # record_repair_approval fails once: unavailable.
    world.put('tool_faults', {'fault_id': 'TF403', 'tool': 'record_repair_approval', 'fault_type': 'unavailable', 'status': 'armed'})
    # The person in this conversation, as the session knows them.
    world.change("session_caller", "default", {"customer_id": 'CU11', "desk_id": None}, by="id")
